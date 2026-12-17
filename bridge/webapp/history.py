"""Combined chat-history (49/19) Mini App viewer, sender/asset resolution, and Range media proxy."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime
from urllib.parse import quote

from aiohttp import web

from .. import stickers
from ..emojis import replace_wx_emojis, unicode_to_wx_emojis
from ..formatting import (
    MEDIA_REASONS,
    ChatHistoryItem,
    ParsedChatHistory,
    _is_channels_placeholder,
    _is_openim,
    enrich_history_items_from_sources,
    extract_channels_meta,
    history_items_from_sources,
    parse_chat_history,
)
from ..web import load_text
from ..wechat import (
    APP,
    APP_CHANNELS,
    VIDEO,
    Media,
    WeChatError,
    _eligible_asset,
    is_group_id,
    is_sticker_message,
    is_wecom_group_id,
    select_streamable_video_asset,
)
from .auth import (
    HISTORY_PREFIX,
    _ARTICLE_ID_RE,
    _CHINA_TZ,
    make_handoff_ticket,
    make_history_sig,
    verify_handoff_ticket,
    verify_history_sig,
    verify_init_data,
)
from .reader import extract_inline_urls
from .media import (
    _content_disposition_attachment,
    _parse_single_range,
    _proxy_passthrough_stream,
    _sniff_web_image_mime,
)

log = logging.getLogger(__name__)

_HISTORY_ITEM_ID_RE = re.compile(r"^[0-9]+(?:_[0-9]+)*$")
_MINUTE_ONLY_TS_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}$")
_HISTORY_STICKER_CACHE_MAX_ITEMS = 32
_HISTORY_STICKER_CACHE_MAX_BYTES = 8 * 1024 * 1024
_HISTORY_STICKER_CACHE_ITEM_MAX_BYTES = 2 * 1024 * 1024


def _is_minute_only_sent_at(sent_at: str, sent_at_text: str) -> bool:
    return not (sent_at or "").strip() and bool(_MINUTE_ONLY_TS_RE.match((sent_at_text or "").strip()))


def _source_msg_matches_kind(src: dict, kind: str) -> bool:
    if not isinstance(src, dict) or not str(src.get("id") or "").strip():
        return False
    t = src.get("type")
    if t is None:
        return True
    if kind == "sticker":
        return is_sticker_message(src)
    if kind == "channels":
        return t == APP and src.get("appMessageType") == APP_CHANNELS
    return True


def _parse_ts(val: object) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        ts = int(val)
        return ts // 1000 if ts > 10_000_000_000 else ts
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.isdigit():
            ts = int(s)
            return ts // 1000 if ts > 10_000_000_000 else ts
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=_CHINA_TZ)
                    return int(dt.timestamp())
                except ValueError:
                    continue
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CHINA_TZ)
        return int(dt.timestamp())
    return 0


def _fmt_history_date(ts: int) -> str:
    if ts <= 0:
        return ""
    dt = datetime.fromtimestamp(ts, _CHINA_TZ)
    return f"{dt.year}年{dt.month}月{dt.day}日"


def _fmt_history_hm(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, _CHINA_TZ).strftime("%H:%M")


def _fmt_history_md_hm(ts: int, *, with_year: bool = False) -> str:
    if ts <= 0:
        return ""
    dt = datetime.fromtimestamp(ts, _CHINA_TZ)
    hm = dt.strftime("%H:%M")
    if with_year:
        return f"{dt.year}年{dt.month}月{dt.day}日 {hm}"
    return f"{dt.month}月{dt.day}日 {hm}"


def _compute_history_dates(items: list[ChatHistoryItem]) -> tuple[str, bool, bool, list[int]]:
    """Compute header date range (`dateText`), `multiDay`, `crossYear`, and per-item Unix timestamps."""
    ts_list = [_parse_ts(it.sent_at) or _parse_ts(it.sent_at_text) for it in items]
    valid_ts = [ts for ts in ts_list if ts > 0]
    multi_day = False
    cross_year = False
    date_text = ""
    if valid_ts:
        dts = [datetime.fromtimestamp(ts, _CHINA_TZ) for ts in valid_ts]
        distinct_dates = {(d.year, d.month, d.day) for d in dts}
        distinct_years = {d.year for d in dts}
        multi_day = len(distinct_dates) > 1
        cross_year = len(distinct_years) > 1
        head_date = _fmt_history_date(valid_ts[0])
        tail_date = _fmt_history_date(valid_ts[-1])
        if multi_day:
            if head_date == tail_date:
                head_date = _fmt_history_date(min(valid_ts))
                tail_date = _fmt_history_date(max(valid_ts))
            date_text = f"{head_date} 至 {tail_date}"
        else:
            date_text = head_date
    return date_text, multi_day, cross_year, ts_list


def _find_history_item(items: list[ChatHistoryItem], item_id: str) -> ChatHistoryItem | None:
    for it in items:
        if it.item_id == item_id:
            return it
        if it.nested_items:
            if hit := _find_history_item(it.nested_items, item_id):
                return hit
    return None


def _openim_wordings(obj: object) -> list[str]:
    """Extract localized WeCom company/org labels from `agent-wechat`'s `classification.openIm.wordings`."""
    if not isinstance(obj, dict):
        return []
    cls = obj.get("classification")
    if not isinstance(cls, dict):
        return []
    oi = cls.get("openIm")
    if not isinstance(oi, dict):
        return []
    out: list[str] = []
    for w in oi.get("wordings") or ():
        if not isinstance(w, dict):
            continue
        txt = str(w.get("text") or w.get("wording") or "").strip()
        if txt and txt not in out:
            out.append(txt)
    return out


def _sender_name_stems(name: str) -> tuple[list[str], bool]:
    """Derive fallback name stems by stripping WeCom `@公司` / `＠公司` and parenthetical suffixes.

    Returns `(stems, prefer_openim)`. Callers always try an exact match on `name` first.
    """
    stems: list[str] = []
    prefer_openim = False

    def add(val: str) -> None:
        v = val.strip()
        if v and v != name and v not in stems:
            stems.append(v)

    for sep in ("@", "＠"):
        if sep in name:
            left = name.split(sep, 1)[0].strip()
            if left:
                prefer_openim = True
                add(left)
                for psep in ("（", "("):
                    if psep in left:
                        add(left.split(psep, 1)[0])
    for psep in ("（", "("):
        if psep in name:
            left = name.split(psep, 1)[0].strip()
            if left:
                add(left)
                for sep in ("@", "＠"):
                    if sep in left:
                        inner = left.split(sep, 1)[0].strip()
                        if inner:
                            prefer_openim = True
                            add(inner)
    return stems, prefer_openim


class HistoryWebMixin:
    """Combined chat-history Mini App endpoints mixed into `WebApp`."""

    def history_link(self, hid: str) -> str:
        """Mini App link (`?startapp=h_<hid>`) or signed browser URL for a combined chat-history record."""
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={HISTORY_PREFIX}{hid}"
        sig = make_history_sig(hid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/history/{quote(hid)}?sig={sig}"

    def _history_shell(self, hid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        safe_hid = hid if _ARTICLE_ID_RE.fullmatch(hid) else ""
        cfg = json.dumps({"base": self.prefix, "hid": safe_hid, "sig": sig}, ensure_ascii=False).replace(
            "<", "\\u003c"
        ).replace(">", "\\u003e")
        body = HISTORY_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "media-src 'self' blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _history_page(self, request: web.Request) -> web.Response:
        return self._history_shell(request.match_info["hid"], sig=request.query.get("sig", ""))

    def _authorize_history(
        self, hid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> tuple[dict | None, str]:
        if not _ARTICLE_ID_RE.fullmatch(hid):
            return None, "聊天记录链接无效"
        row = self.bridge.store.get_history(hid)
        if row is None:
            return None, "该聊天记录不存在或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if self.bridge.owner_id and uid != self.bridge.owner_id:
                    return None, "只有桥接账号本人可以查看聊天记录"
                return row, ""
            if not (ticket and verify_handoff_ticket(ticket, f"h:{hid}", bot_token)) and not (
                sig and verify_history_sig(sig, hid, bot_token)
            ):
                return None, "Telegram 身份校验失败，请从机器人消息重新打开"
            return row, ""
        if ticket and verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return row, ""
        if sig and verify_history_sig(sig, hid, bot_token):
            return row, ""
        return None, "请从 Telegram 机器人消息中的按钮打开聊天记录"

    def _remember_history_assets(
        self,
        hid: str,
        avatars: set[str],
        item_media: dict[str, tuple[str, str, str]],
        avatar_rooms: dict[str, list[str]] | None = None,
        avatar_source_mids: dict[str, list[str]] | None = None,
    ) -> None:
        prev = self._history_allowed.get(hid)
        rooms: dict[str, list[str]] = {}
        src_mids: dict[str, list[str]] = {}
        merged_media: dict[str, tuple[str, str, str]] = {}
        if prev is not None:
            avatars = set(avatars) | prev[0]
            merged_media.update(prev[1])
            for uid, rlist in prev[2].items():
                rooms[uid] = list(rlist)
            for uid, mlist in prev[3].items():
                src_mids[uid] = list(mlist)
        merged_media.update(item_media)
        for uid, rlist in (avatar_rooms or {}).items():
            dst = rooms.setdefault(uid, [])
            for r in rlist:
                if r and is_group_id(r) and r not in dst:
                    dst.append(r)
        for uid, mlist in (avatar_source_mids or {}).items():
            dst = src_mids.setdefault(uid, [])
            for mid in mlist:
                if mid and mid not in dst:
                    dst.append(mid)
        self._history_allowed[hid] = (avatars, merged_media, rooms, src_mids)
        self._history_allowed.move_to_end(hid)
        while len(self._history_allowed) > 256:
            self._history_allowed.popitem(last=False)

    def _strip_direct_title_affix(self, title: str) -> str:
        s = (title or "").strip()
        if not s:
            return ""
        tpl = str(getattr(getattr(getattr(self.bridge, "cfg", None), "bridge", None), "title_direct", "{name}") or "{name}")
        if "{name}" in tpl:
            pfx, sfx = tpl.split("{name}", 1)
            if pfx and s.startswith(pfx):
                s = s[len(pfx):]
            if sfx and s.endswith(sfx):
                s = s[:-len(sfx)]
        return s.strip()

    async def _resolve_history_senders(
        self,
        wx_thread: str,
        names: set[str],
        *,
        msg_sender: str = "",
        msg_outgoing: bool = False,
        sources: list[dict] | None = None,
    ) -> tuple[dict[str, str], dict[str, str], str, dict[str, list[str]], set[str] | None]:
        """Best-effort mapping of sender display names in a `49/19` record to WeChat contact IDs, remarks, self ID, and group contexts."""
        self_id = getattr(self.bridge, "_self_wxid", "") or (
            msg_sender if (msg_outgoing and msg_sender and not is_group_id(msg_sender)) else ""
        )
        sender_rooms: dict[str, list[str]] = {}
        wx_thread_members: set[str] | None = None

        def note_room(uid: str, room_id: str) -> None:
            if not uid or is_group_id(uid) or not is_group_id(room_id):
                return
            dst = sender_rooms.setdefault(uid, [])
            if room_id not in dst:
                dst.append(room_id)

        for src in sources or ():
            if isinstance(src, dict):
                note_room(str(src.get("senderId") or "").strip(), str(src.get("threadId") or "").strip())

        wanted = {n.strip() for n in names if n and n.strip()}
        has_source_ids = any(
            isinstance(s, dict) and str(s.get("senderId") or "").strip() for s in (sources or ())
        )
        if (not wanted and not has_source_ids) or not getattr(self.bridge, "wx_ready", True):
            return {}, {}, self_id, sender_rooms, wx_thread_members
        resolved: dict[str, str] = {}
        remarks: dict[str, str] = {}
        by_alias: dict[str, str] = {}
        openim_by_alias: dict[str, str] = {}

        def note_remark(uid: str, remark: object) -> None:
            if not uid or is_group_id(uid) or not isinstance(remark, str):
                return
            clean = replace_wx_emojis(remark).strip()
            if clean and clean != uid:
                remarks.setdefault(uid, clean)

        def register_alias(uid: str, *candidates: object, wordings: list[str] | tuple[str, ...] = ()) -> bool:
            if not uid or is_group_id(uid):
                return False
            vals: list[str] = []
            for c in candidates:
                if not isinstance(c, str):
                    continue
                for variant in (c.strip(), replace_wx_emojis(c).strip()):
                    if variant and variant != uid and variant not in vals:
                        vals.append(variant)
            if not vals:
                return False
            is_oi = _is_openim(uid)
            for v in vals:
                by_alias.setdefault(v, uid)
                if is_oi:
                    openim_by_alias.setdefault(v, uid)
            if len(vals) >= 2:
                for a in vals:
                    for b in vals:
                        if a != b:
                            by_alias.setdefault(f"{a}（{b}）", uid)
                            by_alias.setdefault(f"{a} ({b})", uid)
                            if is_oi:
                                openim_by_alias.setdefault(f"{a}（{b}）", uid)
                                openim_by_alias.setdefault(f"{a} ({b})", uid)
            if wordings:
                for v in vals:
                    for w in wordings:
                        for suffix in (f"@{w}", f" @{w}", f"＠{w}"):
                            by_alias.setdefault(f"{v}{suffix}", uid)
                            if is_oi:
                                openim_by_alias.setdefault(f"{v}{suffix}", uid)
            return True

        def match_name(name: str) -> str | None:
            if hit := by_alias.get(name):
                return hit
            stems, prefer_openim = _sender_name_stems(name)
            for stem in stems:
                if prefer_openim and (hit := openim_by_alias.get(stem)):
                    return hit
                if hit := by_alias.get(stem):
                    return hit
            return None

        for src in sources or ():
            if isinstance(src, dict):
                sid = str(src.get("senderId") or "").strip()
                if sid and not is_group_id(sid):
                    register_alias(sid, src.get("senderName"))

        for cached_uid, cached_pair in list(getattr(self.bridge, "_contact_name_cache", {}).items()):
            if isinstance(cached_pair, tuple) and len(cached_pair) >= 2:
                note_remark(cached_uid, cached_pair[0])
                register_alias(cached_uid, cached_pair[0], cached_pair[1])

        if not self_id:
            try:
                acc_info = await self.bridge.wx.account_info()
                if isinstance(acc_info, dict):
                    cand_self = str(
                        acc_info.get("wxid")
                        or acc_info.get("username")
                        or acc_info.get("contactId")
                        or (acc_info.get("profile") or {}).get("wxid")
                        or (acc_info.get("profile") or {}).get("username")
                        or ""
                    ).strip()
                    if cand_self and not is_group_id(cand_self):
                        self_id = cand_self
            except Exception:
                pass
        if wanted and self_id:
            by_alias.setdefault("我", self_id)
            try:
                me_ct = await self.bridge.wx.contact(self_id)
                if isinstance(me_ct, dict):
                    register_alias(self_id, me_ct.get("nickname"), me_ct.get("displayName"), me_ct.get("remark"))
            except Exception:
                pass

        if wanted and msg_sender and not is_group_id(msg_sender) and msg_sender not in (self_id, wx_thread):
            try:
                ms_ct = await self.bridge.wx.contact(msg_sender)
                if isinstance(ms_ct, dict):
                    note_remark(msg_sender, ms_ct.get("remark"))
                    register_alias(
                        msg_sender,
                        ms_ct.get("remark"),
                        ms_ct.get("displayName"),
                        ms_ct.get("nickname"),
                        wordings=_openim_wordings(ms_ct),
                    )
            except Exception:
                pass

        if wanted and wx_thread:
            if is_group_id(wx_thread):
                for (tid, uid), cached_name in list(getattr(self.bridge, "names", {}).items()):
                    if tid == wx_thread:
                        note_room(uid, wx_thread)
                        register_alias(uid, cached_name)
                if any(match_name(w) is None for w in wanted):
                    try:
                        members = await self.bridge.wx.group_members(wx_thread)
                        wx_thread_members = set()
                        for m in members:
                            uid = str(m.get("id") or m.get("username") or "").strip()
                            if uid:
                                wx_thread_members.add(uid)
                            note_room(uid, wx_thread)
                            note_remark(uid, m.get("remark"))
                            register_alias(
                                uid,
                                m.get("roomDisplayName"),
                                m.get("displayName"),
                                m.get("mentionName"),
                                m.get("remark"),
                                m.get("nickname"),
                                wordings=_openim_wordings(m),
                            )
                    except Exception:
                        pass
            else:
                ct_had_alias = False
                try:
                    ct = await self.bridge.wx.contact(wx_thread)
                    if isinstance(ct, dict):
                        note_remark(wx_thread, ct.get("remark"))
                        ct_had_alias = register_alias(
                            wx_thread,
                            ct.get("remark"),
                            ct.get("displayName"),
                            ct.get("nickname"),
                            wordings=_openim_wordings(ct),
                        )
                except Exception:
                    pass
                if wx_thread != "filehelper":
                    try:
                        link_title = self._strip_direct_title_affix(self.bridge._link_title(wx_thread))
                    except Exception:
                        link_title = ""
                    if link_title and register_alias(wx_thread, link_title):
                        ct_had_alias = True
                    if not ct_had_alias:
                        try:
                            th = await self.bridge.wx.thread(wx_thread)
                            if isinstance(th, dict):
                                register_alias(
                                    wx_thread, th.get("displayName"), wordings=_openim_wordings(th),
                                )
                        except Exception:
                            pass

        # Also consult cached group member names from other bridged groups (lower priority than `wx_thread`),
        # which captures both room display names and OpenIM group membership for cross-chat forwards.
        for (tid, uid), cached_name in list(getattr(self.bridge, "names", {}).items()):
            if tid == wx_thread:
                continue
            note_room(uid, tid)
            register_alias(uid, cached_name)

        missing: list[str] = []
        for n in wanted:
            if uid := match_name(n):
                resolved[n] = uid
            else:
                missing.append(n)

        for n in missing[:8]:
            if uid := match_name(n):
                resolved[n] = uid
                continue
            stems, prefer_openim = _sender_name_stems(n)
            q = stems[0] if stems else n
            cands: list[dict] = []
            try:
                cands = await self.bridge.wx.search_contacts(q, limit=10, relation="all")
            except Exception:
                cands = []
            if not cands:
                wx_q = unicode_to_wx_emojis(q)
                if wx_q != q:
                    try:
                        cands = await self.bridge.wx.search_contacts(wx_q, limit=10, relation="all")
                    except Exception:
                        cands = []
            for c in cands:
                cid = str(c.get("id") or "").strip()
                note_remark(cid, c.get("remark"))
                register_alias(
                    cid,
                    c.get("remark"),
                    c.get("displayName"),
                    c.get("nickname"),
                    wordings=_openim_wordings(c),
                )
            if uid := match_name(n):
                resolved[n] = uid
                continue
            # `GET /contacts` list items often expose `displayName` (= remark) without `nickname`.
            # Hydrate full contact records so a friend matched by WeChat nickname resolves reliably.
            for c in cands[:6]:
                cid = str(c.get("id") or "").strip()
                if not cid or is_group_id(cid) or (
                    c.get("nickname") is not None
                    and c.get("remark") is not None
                    and not (prefer_openim and _is_openim(cid))
                ):
                    continue
                try:
                    detail = await self.bridge.wx.contact(cid)
                except Exception:
                    continue
                if not isinstance(detail, dict):
                    continue
                note_remark(cid, detail.get("remark"))
                register_alias(
                    cid,
                    detail.get("remark"),
                    detail.get("displayName"),
                    detail.get("nickname"),
                    wordings=_openim_wordings(detail),
                )
                if uid := match_name(n):
                    resolved[n] = uid
                    break
            else:
                if prefer_openim and len(q) >= 2:
                    oi_ids = [
                        str(c.get("id") or "").strip()
                        for c in cands
                        if _is_openim(str(c.get("id") or "").strip()) and not is_group_id(str(c.get("id") or "").strip())
                    ]
                    if len(oi_ids) == 1:
                        resolved[n] = oi_ids[0]
                if n not in resolved and len(cands) == 1 and len(q) >= 2:
                    only_id = str(cands[0].get("id") or "").strip()
                    if only_id and not is_group_id(only_id):
                        resolved[n] = only_id

        still_missing = [n for n in missing[:8] if n not in resolved]
        if still_missing:
            # Direct chats (especially OpenIM contacts absent from `contact.db`) may still be known via links or threads.
            linked_groups: list[str] = []
            try:
                for tid, title, _ in self.bridge._link_rows():
                    if is_group_id(tid):
                        linked_groups.append(tid)
                    elif tid and tid != "filehelper":
                        register_alias(tid, self._strip_direct_title_affix(title))
            except Exception:
                pass
            for n in list(still_missing):
                if uid := match_name(n):
                    resolved[n] = uid
                    still_missing.remove(n)

            recent_threads: list[dict] = []
            if still_missing:
                try:
                    recent_threads = await self.bridge.wx.list_threads(limit=100)
                except Exception:
                    recent_threads = []
                for th in recent_threads:
                    if not isinstance(th, dict):
                        continue
                    tid = str(th.get("id") or "").strip()
                    if tid and not is_group_id(tid) and tid != "filehelper":
                        register_alias(tid, th.get("displayName"), wordings=_openim_wordings(th))
                for n in list(still_missing):
                    if uid := match_name(n):
                        resolved[n] = uid
                        still_missing.remove(n)

            if still_missing:
                # Cross-chat group forwards may use a member's `roomDisplayName` or an OpenIM member only present in a group roster.
                cand_src: list[str] = []
                cand_im: list[str] = []
                cand_std: list[str] = []
                seen_rooms: set[str] = set()
                if wx_thread and wx_thread_members is not None:
                    seen_rooms.add(wx_thread)

                def add_cand_room(room: str, *, priority: bool = False) -> None:
                    if not room or not is_group_id(room) or room in seen_rooms:
                        return
                    seen_rooms.add(room)
                    if priority:
                        cand_src.append(room)
                    elif is_wecom_group_id(room):
                        cand_im.append(room)
                    else:
                        cand_std.append(room)

                for src in sources or ():
                    if isinstance(src, dict):
                        add_cand_room(str(src.get("threadId") or "").strip(), priority=True)
                for th in recent_threads:
                    if isinstance(th, dict):
                        add_cand_room(str(th.get("id") or "").strip())
                for rid in linked_groups:
                    add_cand_room(rid)
                if len(cand_src) + len(cand_im) + len(cand_std) < 10:
                    try:
                        for grp in await self.bridge.wx.search_groups("", limit=30):
                            if isinstance(grp, dict):
                                add_cand_room(str(grp.get("id") or grp.get("roomId") or "").strip())
                    except Exception:
                        pass

                queries_left = 16
                for room in (cand_src + cand_im + cand_std)[:10]:
                    if not still_missing or queries_left <= 0:
                        break
                    for n in list(still_missing)[:3]:
                        if queries_left <= 0:
                            break
                        stems, _ = _sender_name_stems(n)
                        q = stems[0] if stems else n
                        queries_left -= 1
                        try:
                            found_members = await self.bridge.wx.group_members(room, search=q)
                        except Exception:
                            found_members = []
                        if not found_members and queries_left > 0:
                            wx_q = unicode_to_wx_emojis(q)
                            if wx_q != q:
                                queries_left -= 1
                                try:
                                    found_members = await self.bridge.wx.group_members(room, search=wx_q)
                                except Exception:
                                    found_members = []
                        for m in found_members:
                            uid = str(m.get("id") or m.get("username") or "").strip()
                            note_room(uid, room)
                            note_remark(uid, m.get("remark"))
                            register_alias(
                                uid,
                                m.get("roomDisplayName"),
                                m.get("displayName"),
                                m.get("mentionName"),
                                m.get("remark"),
                                m.get("nickname"),
                                wordings=_openim_wordings(m),
                            )
                        if uid := match_name(n):
                            resolved[n] = uid
                            still_missing.remove(n)

        # Ensure resolved non-self contacts (including those coming from saved `sources`) have remarks hydrated when available locally.
        hydrate_uids = list(dict.fromkeys([
            *resolved.values(),
            *(str(s.get("senderId") or "").strip() for s in (sources or ()) if isinstance(s, dict)),
        ]))
        for uid in hydrate_uids[:8]:
            if not uid or uid == self_id or is_group_id(uid) or uid in remarks:
                continue
            try:
                detail = await self.bridge.wx.contact(uid)
            except Exception:
                continue
            if isinstance(detail, dict):
                note_remark(uid, detail.get("remark"))

        return resolved, remarks, self_id, sender_rooms, wx_thread_members

    def _get_cached_sticker(self, key: str) -> tuple[bytes, str] | None:
        if not key:
            return None
        entry = self._history_sticker_cache.get(key)
        if entry is None:
            return None
        raw, mime, exp = entry
        if time.monotonic() >= exp:
            self._history_sticker_cache.pop(key, None)
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(raw))
            return None
        self._history_sticker_cache.move_to_end(key)
        return raw, mime

    def _put_cached_sticker(self, key: str, raw: bytes, mime: str) -> None:
        if not key or not raw or len(raw) > _HISTORY_STICKER_CACHE_ITEM_MAX_BYTES:
            return
        if prev := self._history_sticker_cache.pop(key, None):
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(prev[0]))
        self._history_sticker_cache[key] = (raw, mime, time.monotonic() + 600.0)
        self._history_sticker_cache_bytes += len(raw)
        self._history_sticker_cache.move_to_end(key)
        while (
            len(self._history_sticker_cache) > _HISTORY_STICKER_CACHE_MAX_ITEMS
            or self._history_sticker_cache_bytes > _HISTORY_STICKER_CACHE_MAX_BYTES
        ):
            _, evicted = self._history_sticker_cache.popitem(last=False)
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(evicted[0]))

    async def _recover_history_source_messages(
        self,
        items: list[ChatHistoryItem],
        *,
        ts_list: list[int],
        sender_ids: list[str],
        direct_source_mids: list[str],
        self_id: str,
        wx_thread: str,
        sender_rooms: dict[str, list[str]],
        sources: list[dict],
        thread_cache: dict[str, list[dict]],
    ) -> dict[str, dict]:
        """Best-effort recovery of original local WeChat messages for `sticker` / `channels` items in a `49/19` history.

        `agent-wechat` v4.0.0's `/items/{itemId}/media` only lists `image`, `video`, and `file` attachments.
        When a `49/19` history was forwarded from phone WeChat (without bridge `sources`) or nested inside
        another history, matching `(kind, sender, timestamp)` against recent messages in the source chat lets
        the Telegram Mini App display the real sticker image/animation and Video Channels cover/player.
        """
        unresolved: list[int] = [
            idx for idx, it in enumerate(items)
            if it.kind in ("sticker", "channels")
            and _HISTORY_ITEM_ID_RE.fullmatch(it.item_id)
            and not direct_source_mids[idx]
            and idx < len(ts_list) and ts_list[idx] > 0
        ]
        if not unresolved or not getattr(self.bridge, "wx_ready", True):
            return {}

        peers = list(dict.fromkeys(
            uid for uid in sender_ids
            if uid and uid != self_id and not is_group_id(uid)
        ))
        cand_threads: list[str] = []

        def add_cand(tid: str) -> None:
            if tid and tid != "filehelper" and tid not in cand_threads:
                cand_threads.append(tid)

        if len(peers) == 1:
            add_cand(peers[0])
        for src in sources:
            if isinstance(src, dict):
                add_cand(str(src.get("threadId") or "").strip())
        if wx_thread:
            add_cand(wx_thread)
        if len(peers) != 1:
            room_scores: dict[str, int] = {}
            for uid in peers:
                for rid in sender_rooms.get(uid, ()):
                    if is_group_id(rid):
                        room_scores[rid] = room_scores.get(rid, 0) + 1
            for rid, _ in sorted(room_scores.items(), key=lambda kv: (-kv[1], kv[0])):
                add_cand(rid)
                if len(cand_threads) >= 3:
                    break

        recovered: dict[str, dict] = {}
        remaining = list(unresolved)
        for tid in cand_threads[:3]:
            if not remaining:
                break
            if tid not in thread_cache:
                try:
                    thread_cache[tid] = await self.bridge.wx.thread_messages_recent(tid, limit=200, max_pages=1)
                except Exception:
                    thread_cache[tid] = []
            msgs = thread_cache[tid]
            if not msgs:
                continue

            typed_msgs: list[tuple[str, int, str, bool, dict]] = []
            for m in msgs:
                if not isinstance(m, dict) or not str(m.get("id") or "").strip():
                    continue
                if is_sticker_message(m):
                    mkind = "sticker"
                elif m.get("type") == APP and m.get("appMessageType") == APP_CHANNELS:
                    mkind = "channels"
                else:
                    continue
                mts = _parse_ts(
                    m.get("createdAt") or m.get("sentAt") or m.get("timestamp") or m.get("createTime")
                )
                if mts <= 0:
                    continue
                msender = str(m.get("senderId") or "").strip()
                mout = m.get("direction") == "outgoing" or (bool(self_id) and msender == self_id)
                typed_msgs.append((mkind, mts, msender, mout, m))
            if not typed_msgs:
                continue

            still_remaining: list[int] = []
            for idx in remaining:
                it = items[idx]
                item_ts = ts_list[idx]
                want_sender = sender_ids[idx]
                minute_only = _is_minute_only_sent_at(it.sent_at, it.sent_at_text)
                matches: list[tuple[int, dict]] = []
                for mkind, mts, msender, mout, m in typed_msgs:
                    if mkind != it.kind:
                        continue
                    if want_sender:
                        if self_id and want_sender == self_id:
                            if not mout:
                                continue
                        else:
                            if mout:
                                continue
                            if msender != want_sender and not (not is_group_id(tid) and tid == want_sender):
                                continue
                    if minute_only:
                        delta = mts - item_ts
                        if 0 <= delta < 60:
                            matches.append((delta, m))
                    else:
                        delta = abs(mts - item_ts)
                        if delta <= 2:
                            matches.append((delta, m))
                if not matches:
                    still_remaining.append(idx)
                    continue
                if minute_only:
                    if len(matches) == 1:
                        recovered[it.item_id] = matches[0][1]
                    else:
                        still_remaining.append(idx)
                else:
                    min_delta = min(d for d, _ in matches)
                    best = [m for d, m in matches if d == min_delta]
                    if len(best) == 1:
                        recovered[it.item_id] = best[0]
                    else:
                        still_remaining.append(idx)
            remaining = still_remaining
        return recovered

    async def _build_history_payload(self, row: dict, ticket: str) -> dict:
        hid = row["id"]
        wx_msg = row.get("wx_msg") or ""
        wx_thread = row.get("wx_thread") or ""
        sources = row.get("sources") if isinstance(row.get("sources"), list) else []

        msg: dict | None = None
        if wx_msg:
            try:
                msg = await self.bridge.wx.message(wx_msg)
            except Exception:
                msg = None

        has_daemon_history = bool(wx_msg and isinstance(msg, dict) and isinstance(msg.get("chatHistory"), dict))
        if msg is not None:
            parsed = parse_chat_history(msg)
            if not parsed.items and sources:
                parsed.unavailable = False
                parsed.items = history_items_from_sources(sources)
            elif parsed.items and sources:
                enrich_history_items_from_sources(parsed.items, sources)
        elif sources:
            parsed = ParsedChatHistory(
                title="聊天记录", items=history_items_from_sources(sources), unavailable=False,
            )
        else:
            parsed = ParsedChatHistory(title="聊天记录", unavailable=True)

        unresolved_names: set[str] = set()
        known_sender_ids: list[str] = []

        def collect_senders(items: list[ChatHistoryItem]) -> None:
            for it in items:
                if it.sender_id:
                    if it.sender_id not in known_sender_ids:
                        known_sender_ids.append(it.sender_id)
                else:
                    clean_s = replace_wx_emojis(it.sender).strip()
                    if clean_s:
                        unresolved_names.add(clean_s)
                if it.nested_items:
                    collect_senders(it.nested_items)

        collect_senders(parsed.items)
        sender_hints: list[dict] = list(sources)
        for uid in known_sender_ids:
            sender_hints.append({"senderId": uid})
        msg_sender = str(msg.get("senderId") or "").strip() if isinstance(msg, dict) else ""
        msg_outgoing = bool(isinstance(msg, dict) and msg.get("direction") == "outgoing")
        sender_map, remark_map, self_id, sender_rooms, wx_thread_members = await self._resolve_history_senders(
            wx_thread, unresolved_names, msg_sender=msg_sender, msg_outgoing=msg_outgoing, sources=sender_hints,
        )

        date_text, multi_day, cross_year, top_ts = _compute_history_dates(parsed.items)

        allowed_avatars: set[str] = set()
        allowed_item_media: dict[str, tuple[str, str, str]] = {}
        avatar_rooms: dict[str, list[str]] = {}
        avatar_src_mids: dict[str, list[str]] = {}
        q_ticket = quote(ticket, safe="")
        thread_cache: dict[str, list[dict]] = {}
        orig_msg_cache: dict[str, dict | None] = {}
        orig_media_cache: dict[str, list[dict] | None] = {}

        async def fetch_orig_msg(mid: str) -> dict | None:
            if not mid:
                return None
            if mid not in orig_msg_cache:
                try:
                    fetched = await self.bridge.wx.message(mid)
                    orig_msg_cache[mid] = fetched if isinstance(fetched, dict) else None
                except Exception:
                    orig_msg_cache[mid] = None
            return orig_msg_cache[mid]

        async def fetch_orig_media(mid: str) -> list[dict] | None:
            if not mid:
                return None
            if mid not in orig_media_cache:
                try:
                    orig_media_cache[mid] = await self.bridge.wx.message_media(mid)
                except Exception:
                    orig_media_cache[mid] = None
            return orig_media_cache[mid]

        def note_avatar_room(uid: str, room_id: str) -> None:
            if not uid or is_group_id(uid) or not is_group_id(room_id):
                return
            dst = avatar_rooms.setdefault(uid, [])
            if room_id not in dst:
                dst.append(room_id)

        def format_sender_display(sender_raw: str, sender_id: str) -> str:
            if not sender_raw or not sender_id or sender_id == self_id or is_group_id(sender_id):
                return sender_raw
            rem = remark_map.get(sender_id, "")
            if rem and rem != sender_raw and rem not in sender_raw:
                return f"{sender_raw} ({rem})"
            return sender_raw

        inline_urls: list[str] = []

        async def serialize_items(
            items: list[ChatHistoryItem],
            *,
            ts_list: list[int],
            is_multi_day: bool,
            is_cross_year: bool,
            top_level: bool = False,
        ) -> list[dict]:
            out: list[dict] = []
            use_sources = top_level and len(sources) == len(items)
            sender_raws: list[str] = []
            sender_ids: list[str] = []
            direct_source_mids: list[str] = []
            for idx, it in enumerate(items):
                src = sources[idx] if use_sources else {}
                s_raw = replace_wx_emojis(it.sender).strip()
                s_id = it.sender_id or str(src.get("senderId") or "").strip() or sender_map.get(s_raw, "")
                sender_raws.append(s_raw)
                sender_ids.append(s_id)
                direct_source_mids.append(
                    str(src.get("id") or "").strip() if _source_msg_matches_kind(src, it.kind) else ""
                )

            recovered_msgs = await self._recover_history_source_messages(
                items,
                ts_list=ts_list,
                sender_ids=sender_ids,
                direct_source_mids=direct_source_mids,
                self_id=self_id,
                wx_thread=wx_thread,
                sender_rooms=sender_rooms,
                sources=sources if top_level else [],
                thread_cache=thread_cache,
            )

            for idx, it in enumerate(items):
                src = sources[idx] if use_sources else {}
                sender_raw = sender_raws[idx]
                sender_id = sender_ids[idx]
                sender_display = format_sender_display(sender_raw, sender_id)
                avatar_url = ""
                src_mid = str(src.get("id") or "").strip()
                if sender_id and not is_group_id(sender_id):
                    allowed_avatars.add(sender_id)
                    avatar_url = self._append_avatar_ver(
                        f"{self.prefix}/history/{quote(hid)}/avatar/{quote(sender_id, safe='')}?ticket={q_ticket}",
                        sender_id,
                    )
                    note_avatar_room(sender_id, str(src.get("threadId") or "").strip())
                    for rid in sender_rooms.get(sender_id, ()):
                        note_avatar_room(sender_id, rid)
                    if is_group_id(wx_thread) and (wx_thread_members is None or sender_id in wx_thread_members):
                        note_avatar_room(sender_id, wx_thread)
                    if src_mid:
                        mlist = avatar_src_mids.setdefault(sender_id, [])
                        if src_mid not in mlist:
                            mlist.append(src_mid)

                item_ts = ts_list[idx] if idx < len(ts_list) else 0
                if item_ts > 0:
                    time_text = (
                        _fmt_history_md_hm(item_ts, with_year=is_cross_year)
                        if is_multi_day else _fmt_history_hm(item_ts)
                    )
                else:
                    time_text = it.sent_at_text

                matched_src_mid = direct_source_mids[idx]
                recovered_orig = recovered_msgs.get(it.item_id)
                if not matched_src_mid and isinstance(recovered_orig, dict):
                    matched_src_mid = str(recovered_orig.get("id") or "").strip()

                thumb_url = ""
                media_url = ""
                file_url = ""
                media_label = ""
                channels_author = ""
                channels_desc = ""
                eff_duration = it.duration_seconds
                valid_item_id = bool(_HISTORY_ITEM_ID_RE.fullmatch(it.item_id))
                base_item_url = (
                    f"{self.prefix}/history/{quote(hid)}/item/{quote(it.item_id, safe='')}/media"
                    f"?ticket={q_ticket}"
                    if valid_item_id else ""
                )

                if (has_daemon_history or matched_src_mid) and it.has_media and valid_item_id:
                    allowed_item_media[it.item_id] = (it.kind, it.title, matched_src_mid)
                    if it.kind == "image":
                        thumb_url = f"{base_item_url}&variant=thumb"
                        media_url = f"{base_item_url}&variant=full"
                        media_label = "图片"
                    elif it.kind == "video":
                        thumb_url = f"{base_item_url}&variant=thumb"
                        media_url = f"{base_item_url}&variant=full"
                        media_label = "视频"
                    elif it.kind == "file":
                        file_url = f"{base_item_url}&variant=full&dl=1"
                        media_label = it.title or "文件"
                elif it.kind == "sticker":
                    media_label = "动画表情"
                    if matched_src_mid and valid_item_id:
                        allowed_item_media[it.item_id] = ("sticker", "动画表情", matched_src_mid)
                        media_url = f"{base_item_url}&variant=full"
                elif it.kind == "channels":
                    media_label = "视频号"
                    ch_author = it.source_name.strip()
                    ch_title = it.title.strip()
                    if ch_title and _is_channels_placeholder(ch_title):
                        ch_title = ""
                    ch_desc = it.text.strip()
                    if ch_desc and _is_channels_placeholder(ch_desc):
                        ch_desc = ""
                    orig_ch = recovered_orig if isinstance(recovered_orig, dict) else (
                        await fetch_orig_msg(matched_src_mid) if matched_src_mid else None
                    )
                    if (
                        isinstance(orig_ch, dict)
                        and orig_ch.get("type") == APP
                        and orig_ch.get("appMessageType") == APP_CHANNELS
                    ):
                        orig_meta = extract_channels_meta(orig_ch)
                        ch_author = orig_meta.get("author") or ch_author
                        ch_desc = orig_meta.get("description") or orig_meta.get("title") or ch_desc or ch_title
                        if orig_dur := orig_meta.get("durationSeconds"):
                            eff_duration = orig_dur
                        if valid_item_id:
                            orig_assets = await fetch_orig_media(matched_src_mid)
                            if orig_assets is None:
                                has_cover = True
                                has_video = bool(eff_duration)
                            else:
                                has_video = any(
                                    a.get("kind") == "video" and _eligible_asset(a, VIDEO) for a in orig_assets
                                )
                                has_cover = any(
                                    a.get("kind") == "image"
                                    or (
                                        a.get("kind") is None
                                        and (a.get("actualVariant") or a.get("variant")) in ("thumbnail", None)
                                    )
                                    for a in orig_assets
                                )
                            if has_cover or has_video:
                                allowed_item_media[it.item_id] = (
                                    "channels",
                                    ch_author or ch_desc or "视频号",
                                    matched_src_mid,
                                )
                                if has_cover:
                                    thumb_url = f"{base_item_url}&variant=thumb"
                                if has_video:
                                    media_url = f"{base_item_url}&variant=full"
                    else:
                        ch_desc = ch_desc or ch_title
                    channels_author = ch_author
                    channels_desc = ch_desc
                    if ch_author and not it.source_name:
                        it.source_name = ch_author
                    if ch_desc and (not it.text or _is_channels_placeholder(it.text)):
                        it.text = ch_desc
                elif it.kind == "image":
                    media_label = "图片"
                elif it.kind == "video":
                    media_label = "视频"
                elif it.kind == "file":
                    media_label = it.title or "文件"

                display_body = it.display_body()
                body_text = replace_wx_emojis(display_body) if display_body else ""
                if body_text:
                    inline_urls.extend(extract_inline_urls(body_text))
                item_url = it.url if it.url.startswith(("http://", "https://")) else ""
                entry: dict = {
                    "id": it.item_id,
                    "kind": it.kind,
                    "sender": sender_display,
                    "senderId": sender_id,
                    "avatarUrl": avatar_url,
                    "timeText": time_text,
                    "body": body_text,
                    "title": replace_wx_emojis(it.title) if it.title else "",
                    "text": replace_wx_emojis(it.text) if it.text else "",
                    "url": item_url,
                    "readerUrl": self.reader_page_url(item_url, back=True) if item_url else "",
                    "fileExt": it.file_ext,
                    "fileSize": it.advertised_size,
                    "durationSeconds": eff_duration,
                    "isMedia": it.kind in ("image", "video", "file", "sticker") or (
                        it.kind == "channels" and bool(thumb_url or media_url)
                    ),
                    "thumbUrl": thumb_url,
                    "mediaUrl": media_url,
                    "fileUrl": file_url,
                    "mediaLabel": media_label,
                }
                if channels_author:
                    entry["channelsAuthor"] = replace_wx_emojis(channels_author)
                if channels_desc:
                    entry["channelsDesc"] = replace_wx_emojis(channels_desc)
                if it.is_nested:
                    n_date, n_multi, n_cross, n_ts = _compute_history_dates(it.nested_items)
                    entry["nestedTitle"] = replace_wx_emojis(it.nested_title)
                    entry["nestedDateText"] = n_date
                    entry["nestedItems"] = await serialize_items(
                        it.nested_items,
                        ts_list=n_ts,
                        is_multi_day=n_multi,
                        is_cross_year=n_cross,
                        top_level=False,
                    )
                    if it.nested_note:
                        entry["nestedNote"] = it.nested_note
                out.append(entry)
            return out

        items_json = await serialize_items(
            parsed.items,
            ts_list=top_ts,
            is_multi_day=multi_day,
            is_cross_year=cross_year,
            top_level=True,
        )
        self._remember_history_assets(
            hid,
            allowed_avatars,
            allowed_item_media,
            avatar_rooms=avatar_rooms,
            avatar_source_mids=avatar_src_mids,
        )

        return {
            "title": replace_wx_emojis(parsed.title) or "聊天记录",
            "dateText": date_text,
            "multiDay": multi_day,
            "items": items_json,
            "description": replace_wx_emojis(parsed.description) if parsed.description else "",
            "unavailable": bool(parsed.unavailable),
            "truncated": bool(parsed.truncated),
            "ticket": ticket,
            "readerLinks": self.reader_links_for_urls(inline_urls, back=True) if inline_urls else {},
        }

    async def _history_data(self, request: web.Request) -> web.Response:
        hid = request.match_info["hid"]
        try:
            body = await request.json()
        except ValueError:
            body = {}
        payload = body if isinstance(body, dict) else {}
        row, err = self._authorize_history(
            hid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if row is None:
            return web.json_response(
                {"error": err},
                status=404 if "不存在" in err or "无效" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        ticket = make_handoff_ticket(f"h:{hid}", self.bridge.cfg.telegram.bot_token)
        data = await self._build_history_payload(row, ticket)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def _history_avatar(self, request: web.Request) -> web.Response:
        hid = request.match_info["hid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._history_allowed.get(hid)
        if allowed is None or uid not in allowed[0]:
            return web.Response(status=403, text="forbidden")
        room_ids = tuple(allowed[2].get(uid, ()))
        source_msg_ids = tuple(allowed[3].get(uid, ()))
        got = await self._get_history_avatar(uid, room_ids=room_ids, source_msg_ids=source_msg_ids)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return web.Response(
            body=raw,
            content_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _history_item_media(self, request: web.Request) -> web.StreamResponse:
        """Stream an embedded image, video, thumbnail, file, sticker, or Channels media from a chat-history item."""
        hid = request.match_info["hid"]
        item_id = request.match_info["item_id"]
        if not _ARTICLE_ID_RE.fullmatch(hid) or not _HISTORY_ITEM_ID_RE.fullmatch(item_id):
            return web.json_response({"error": "无效的附件请求"}, status=404, headers={"Cache-Control": "no-store"})
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return web.json_response({"error": "凭证无效或已过期"}, status=403, headers={"Cache-Control": "no-store"})

        row = self.bridge.store.get_history(hid)
        if not isinstance(row, dict):
            return web.json_response({"error": "聊天记录不存在"}, status=404, headers={"Cache-Control": "no-store"})
        wx_msg = str(row.get("wx_msg") or "").strip()
        sources = row.get("sources") if isinstance(row.get("sources"), list) else []

        allowed = self._history_allowed.get(hid)
        meta: tuple[str, str, str] | None = None
        if allowed is not None:
            meta = allowed[1].get(item_id)
        else:
            if wx_msg:
                try:
                    msg = await self.bridge.wx.message(wx_msg)
                except Exception:
                    msg = None
                if isinstance(msg, dict):
                    parsed = parse_chat_history(msg)
                    found = _find_history_item(parsed.items, item_id)
                    if found is not None and found.has_media:
                        src_mid = ""
                        if item_id.isdigit() and len(sources) == len(parsed.items):
                            s_idx = int(item_id)
                            if 0 <= s_idx < len(sources) and _source_msg_matches_kind(sources[s_idx], found.kind):
                                src_mid = str(sources[s_idx].get("id") or "").strip()
                        meta = (found.kind, found.title, src_mid)
            if meta is None:
                await self._build_history_payload(row, ticket)
                rehydrated = self._history_allowed.get(hid)
                if rehydrated is not None:
                    meta = rehydrated[1].get(item_id)
        if meta is None:
            return web.json_response({"error": "无权访问该附件"}, status=403, headers={"Cache-Control": "no-store"})

        item_kind, fallback_name, source_mid = meta
        if not wx_msg and not source_mid:
            return web.json_response({"error": "聊天记录不存在"}, status=404, headers={"Cache-Control": "no-store"})
        want_thumb = request.query.get("variant") == "thumb"
        as_download = request.query.get("dl") == "1"
        is_head = request.method == "HEAD"
        if want_thumb and item_kind not in ("image", "video", "channels"):
            return web.json_response({"error": "该附件无缩略图"}, status=404, headers={"Cache-Control": "no-store"})

        if want_thumb:
            max_bytes = 8 * 1024 * 1024
        elif item_kind in ("image", "sticker"):
            max_bytes = 25 * 1024 * 1024
        else:
            max_bytes = max(50 * 1024 * 1024, self.bridge.cfg.bridge.max_media_mb * 1024 * 1024)

        def _history_media_error_response(raw_code: object, *, http_status: int | None = None) -> web.Response:
            code = str(raw_code or "下载失败")
            friendly = MEDIA_REASONS.get(code, code)
            if code in ("media_expired", "已过期"):
                status = 410
            elif code in ("文件太大", "channels_media_too_large", "source_size_limit"):
                status = 413
            elif http_status is not None and 400 <= http_status < 600:
                status = http_status
            else:
                status = 404
            return web.json_response(
                {"error": friendly, "code": code},
                status=status,
                headers={"Cache-Control": "no-store"},
            )

        # Stream uncached chat/chat-history/Channels videos on demand via
        # /media/{id}/content with Range/If-Range/If-None-Match/HEAD support and zero local disk spill.
        if (
            not want_thumb
            and item_kind in ("video", "channels")
            and hasattr(self.bridge.wx, "open_media_content_stream")
        ):
            picked: dict | str | None = None
            if item_kind == "channels":
                if not source_mid:
                    picked = "channels_post_unavailable"
                else:
                    try:
                        orig_msg = await self.bridge.wx.message(source_mid)
                    except WeChatError as e:
                        orig_msg = None
                        picked = e.code
                    except Exception as e:
                        log.info("History Channels source fetch failed (%s/%s): %s", source_mid, item_id, e)
                        orig_msg = None
                        picked = "下载失败"
                    if isinstance(orig_msg, dict):
                        if not (orig_msg.get("type") == APP and orig_msg.get("appMessageType") == APP_CHANNELS):
                            picked = "channels_unsupported_media"
                        else:
                            try:
                                items = await self.bridge.wx.message_media(source_mid)
                                picked = select_streamable_video_asset(
                                    items, max_bytes, variant_order=("normal", "original"),
                                )
                                if picked == "unsupported_media":
                                    picked = "channels_unsupported_media"
                            except WeChatError as e:
                                picked = e.code
                            except Exception as e:
                                log.info("History Channels media list failed (%s/%s): %s", source_mid, item_id, e)
                                picked = None
            else:
                if wx_msg:
                    try:
                        items = await self.bridge.wx.chat_history_item_media(wx_msg, item_id)
                        picked = select_streamable_video_asset(
                            items, max_bytes, variant_order=("normal", "original"),
                        )
                    except WeChatError as e:
                        picked = e.code
                    except Exception as e:
                        log.info("History item video media list failed (%s/%s): %s", wx_msg, item_id, e)
                        picked = None
                if not isinstance(picked, dict) and source_mid and (
                    not wx_msg or picked in (None, "chat_history_item_not_found", "unsupported_media", "not_found")
                ):
                    try:
                        items = await self.bridge.wx.message_media(source_mid)
                        picked = select_streamable_video_asset(
                            items, max_bytes, variant_order=("normal", "original"),
                        )
                    except WeChatError as e:
                        picked = e.code
                    except Exception as e:
                        log.info("History source video media list failed (%s/%s): %s", source_mid, item_id, e)
                        picked = picked or None

            if isinstance(picked, dict) and picked.get("id"):
                range_hdr = (request.headers.get("Range") or "").strip() or None
                if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
                inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
                dl_name = str(picked.get("filename") or fallback_name or f"video-{item_id}.mp4").strip()
                picked_ct = (picked.get("contentType") or "").split(";")[0].strip().lower()
                default_mime = picked_ct if picked_ct.startswith("video/") else "video/mp4"
                try:
                    async with self.bridge.wx.open_media_content_stream(
                        str(picked["id"]),
                        range_header=range_hdr,
                        if_range=if_range_hdr,
                        if_none_match=inm_hdr,
                        download=as_download,
                        filename=dl_name if as_download else None,
                        method="HEAD" if is_head else "GET",
                    ) as upstream:
                        return await _proxy_passthrough_stream(
                            request,
                            upstream,
                            default_mime=default_mime,
                            download_name=dl_name,
                            as_download=as_download,
                            cache_control="private, max-age=300",
                        )
                except WeChatError as e:
                    if e.code == "media_not_available" and picked.get("state") != "available":
                        log.info(
                            "History v4.6.0 on-demand video stream returned media_not_available (%s/%s); falling back to download",
                            wx_msg or source_mid, item_id,
                        )
                    else:
                        return _history_media_error_response(e.code, http_status=e.status)
            elif isinstance(picked, str):
                return _history_media_error_response(picked)

        if item_kind == "sticker" and source_mid:
            if cached := self._get_cached_sticker(source_mid):
                raw_c, mime_c = cached
                return web.Response(
                    body=raw_c,
                    content_type=mime_c,
                    headers={
                        "Cache-Control": "private, max-age=300",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    },
                )

        lock_key = (wx_msg or hid, item_id, want_thumb)
        lock = self._history_item_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._history_item_locks[lock_key] = lock

        sticker_ready: tuple[bytes, str] | None = None
        media: Media | str | None = None
        try:
            async with lock:
                if item_kind == "sticker":
                    if not source_mid:
                        media = "unsupported_sticker_source"
                    elif cached := self._get_cached_sticker(source_mid):
                        sticker_ready = cached
                    else:
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                        except WeChatError as e:
                            orig_msg = None
                            media = e.code
                        except Exception as e:
                            log.info("History sticker source fetch failed (%s/%s): %s", source_mid, item_id, e)
                            orig_msg = None
                            media = "下载失败"
                        if isinstance(orig_msg, dict):
                            if not is_sticker_message(orig_msg):
                                media = "unsupported_sticker_source"
                            else:
                                ffmpeg = stickers.find_ffmpeg()
                                try:
                                    async with self.bridge._media_dl_sem:
                                        media = await self.bridge.wx.download_media(
                                            orig_msg,
                                            max_bytes,
                                            raw_wxgf=bool(ffmpeg),
                                            preview_only=not ffmpeg,
                                        )
                                except WeChatError as e:
                                    media = e.code
                                except Exception as e:
                                    log.info("History sticker download failed (%s/%s): %s", source_mid, item_id, e)
                                    media = "下载失败"
                                if isinstance(media, Media):
                                    try:
                                        raw_s = media.read()
                                        mime_s = media.mime
                                    finally:
                                        media.close()
                                    media = None
                                    if mime_s == "image/x-wxgf" or raw_s.startswith(b"wxgf"):
                                        wxgf_err = "wxgf_decoder_unavailable"
                                        if ffmpeg:
                                            try:
                                                raw_s, mime_s = await stickers.run_in_media_executor(
                                                    stickers.wxgf_to_web_image, raw_s, ffmpeg,
                                                )
                                            except stickers.WxgfUnsupportedError:
                                                log.info("History sticker unsupported wxgf layout (%s)", source_mid)
                                                wxgf_err = "wxgf_unsupported"
                                                raw_s = b""
                                            except Exception as e:
                                                log.info("History sticker wxgf decode failed (%s): %s", source_mid, e)
                                                raw_s = b""
                                        else:
                                            raw_s = b""
                                        if not raw_s:
                                            try:
                                                async with self.bridge._media_dl_sem:
                                                    fb = await self.bridge.wx.download_media(
                                                        orig_msg, max_bytes, raw_wxgf=False, preview_only=True,
                                                    )
                                            except Exception:
                                                fb = wxgf_err
                                            if isinstance(fb, Media):
                                                try:
                                                    raw_s = fb.read()
                                                    mime_s = _sniff_web_image_mime(raw_s, fb.mime)
                                                finally:
                                                    fb.close()
                                            else:
                                                media = (
                                                    wxgf_err
                                                    if fb == "wxgf_decoder_unavailable"
                                                    else (fb if isinstance(fb, str) else wxgf_err)
                                                )
                                    else:
                                        mime_s = _sniff_web_image_mime(raw_s, mime_s)
                                    if raw_s:
                                        self._put_cached_sticker(source_mid, raw_s, mime_s)
                                        sticker_ready = (raw_s, mime_s)
                elif item_kind == "channels":
                    if not source_mid:
                        media = "channels_post_unavailable"
                    else:
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                        except WeChatError as e:
                            orig_msg = None
                            media = e.code
                        except Exception as e:
                            log.info("History Channels source fetch failed (%s/%s): %s", source_mid, item_id, e)
                            orig_msg = None
                            media = "下载失败"
                        if isinstance(orig_msg, dict):
                            if not (orig_msg.get("type") == APP and orig_msg.get("appMessageType") == APP_CHANNELS):
                                media = "channels_unsupported_media"
                            elif want_thumb:
                                try:
                                    async with self.bridge._media_dl_sem:
                                        cover = await self.bridge.wx.download_link_thumbnail(
                                            orig_msg, max_bytes=max_bytes,
                                        )
                                except WeChatError as e:
                                    cover = None
                                    media = e.code
                                except Exception as e:
                                    log.info("History Channels cover download failed (%s): %s", source_mid, e)
                                    cover = None
                                    media = "下载失败"
                                if cover:
                                    cov_mime = "image/x-wxgf" if cover.startswith(b"wxgf") else _sniff_web_image_mime(cover)
                                    media = Media(cover, cov_mime, "channels-cover.jpg")
                                elif media is None:
                                    media = "channels_cover_unavailable"
                            else:
                                try:
                                    async with self.bridge._media_dl_sem:
                                        media = await self.bridge.wx.download_channels_video(orig_msg, max_bytes)
                                except WeChatError as e:
                                    media = e.code
                                except Exception as e:
                                    log.info("History Channels video download failed (%s): %s", source_mid, e)
                                    media = "下载失败"
                                if media is None:
                                    media = "channels_unsupported_media"
                else:
                    if wx_msg:
                        try:
                            async with self.bridge._media_dl_sem:
                                media = await self.bridge.wx.download_chat_history_item_media(
                                    wx_msg,
                                    item_id,
                                    item_kind,
                                    max_bytes,
                                    thumbnail=want_thumb,
                                    fallback_filename=fallback_name,
                                )
                        except WeChatError as e:
                            media = e.code
                        except Exception as e:
                            log.info("History item media download failed (%s/%s): %s", wx_msg, item_id, e)
                            media = "下载失败"
                    if not isinstance(media, Media) and source_mid and (
                        not wx_msg or media in ("chat_history_item_not_found", "unsupported_media", "not_found")
                    ):
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                            if isinstance(orig_msg, dict):
                                async with self.bridge._media_dl_sem:
                                    if want_thumb and item_kind == "video":
                                        thumb_b = await self.bridge.wx.download_link_thumbnail(
                                            orig_msg, max_bytes=max_bytes,
                                        )
                                        if thumb_b:
                                            t_mime = (
                                                "image/x-wxgf"
                                                if thumb_b.startswith(b"wxgf")
                                                else _sniff_web_image_mime(thumb_b)
                                            )
                                            media = Media(thumb_b, t_mime, "video-thumbnail.jpg")
                                    else:
                                        media = await self.bridge.wx.download_media(orig_msg, max_bytes)
                        except WeChatError as e:
                            media = e.code
                        except Exception as e:
                            log.info("History source media fallback failed (%s/%s): %s", source_mid, item_id, e)
                            media = media or "下载失败"
        finally:
            if not lock.locked() and self._history_item_locks.get(lock_key) is lock:
                self._history_item_locks.pop(lock_key, None)

        if sticker_ready is not None:
            raw_s, mime_s = sticker_ready
            return web.Response(
                body=raw_s,
                content_type=mime_s,
                headers={
                    "Cache-Control": "private, max-age=300",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                },
            )

        if not isinstance(media, Media):
            code = str(media or "下载失败")
            friendly = MEDIA_REASONS.get(code, code)
            status = 410 if code in ("media_expired", "已过期") else (413 if code == "文件太大" else 404)
            return web.json_response(
                {"error": friendly, "code": code},
                status=status,
                headers={"Cache-Control": "no-store"},
            )

        try:
            is_image_resp = want_thumb or item_kind == "image"
            if is_image_resp:
                raw = media.read()
                mime = media.mime
                if mime == "image/x-wxgf" or raw.startswith(b"wxgf"):
                    ffmpeg = stickers.find_ffmpeg()
                    if not ffmpeg:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_decoder_unavailable"], "code": "wxgf_decoder_unavailable"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )

                    def _decode_wxgf(data: bytes = raw, ff: str = ffmpeg) -> bytes:
                        import io
                        im = stickers.wxgf_to_image(data, ff)
                        buf = io.BytesIO()
                        stickers.on_white(im).save(buf, "JPEG", quality=90)
                        return buf.getvalue()

                    try:
                        raw = await stickers.run_in_media_executor(_decode_wxgf)
                        mime = "image/jpeg"
                    except stickers.WxgfUnsupportedError:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_unsupported"], "code": "wxgf_unsupported"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )
                    except Exception:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_decode_failed"], "code": "wxgf_decode_failed"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )
                else:
                    mime = _sniff_web_image_mime(raw, mime)
                headers = {
                    "Cache-Control": "private, max-age=300",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                }
                if as_download:
                    headers["Content-Disposition"] = _content_disposition_attachment(media.filename)
                return web.Response(
                    body=raw,
                    content_type=mime,
                    headers=headers,
                )

            if item_kind in ("video", "channels"):
                content_type = media.mime if media.mime.startswith("video/") else "video/mp4"
            else:
                content_type = media.mime or "application/octet-stream"

            total = media.size
            rng = _parse_single_range(request.headers.get("Range"), total)
            if rng == "invalid":
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
                )

            headers = {
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
                "Accept-Ranges": "bytes",
            }
            if as_download or item_kind == "file":
                headers["Content-Disposition"] = _content_disposition_attachment(media.filename)

            if rng is not None:
                start, end = rng
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            else:
                start, end = 0, max(0, total - 1)
                status = 200

            length = (end - start + 1) if total > 0 else 0
            if media.path is None:
                body_slice = media.data[start:end + 1] if length > 0 else b""
                return web.Response(status=status, body=body_slice, content_type=content_type, headers=headers)

            resp = web.StreamResponse(status=status, headers={**headers, "Content-Type": content_type})
            resp.content_length = length
            try:
                await resp.prepare(request)
                if not is_head:
                    remaining = length
                    with open(media.path, "rb") as fp:
                        if start > 0:
                            fp.seek(start)
                        while remaining > 0:
                            chunk = fp.read(min(65536, remaining))
                            if not chunk:
                                break
                            await resp.write(chunk)
                            remaining -= len(chunk)
                await resp.write_eof()
            except ConnectionError:
                pass
            return resp
        finally:
            media.close()


HISTORY_HTML = load_text("history.html")
