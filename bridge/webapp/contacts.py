"""WeChat Contact Profile & Label Editor Mini App routes and RPC."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from urllib.parse import quote

from aiohttp import web

from ..contacts import (
    _CARD_SYSTEM_IDS,
    CHATS_ONLY,
    PRIVACY_FIELDS,
    _digest,
    _esc,
    ago,
    extract_wecom_profile,
    format_contact_added_at,
    format_contact_region,
    format_contact_source,
    friendly,
    one_line,
    op_error,
)
from ..emojis import replace_wx_emojis
from ..formatting import _is_official_account, _is_openim
from ..labels import _sort_labels, validate_label_name
from ..wechat import OP_OK, WeChatError, is_group_id
from .auth import (
    CONTACT_PREFIX,
    make_contact_sig,
    make_handoff_ticket,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_contact_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .media import _sniff_upload_image_mime, cached_binary_response, read_bounded_upload

log = logging.getLogger(__name__)

_CONTACT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_CONTACT_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,54}$")
_DESCRIPTION_MAX_BYTES = 4096
_REMARK_IMAGE_MAX_BYTES = 10 * 1024 * 1024

_CONTACT_CACHE_MAX = 1000
_CONTACT_CACHE_TTL = 300.0
_CONTACT_CACHE_SOFT_TTL = 60.0
_LABELS_CACHE_TTL = 300.0
_LABELS_CACHE_SOFT_TTL = 60.0
_LABELS_PENDING_TTL = 5.0

_RELATION_LABELS = {
    "friend": "微信好友",
    "non_contact": "非好友",
    "unknown": "好友关系未知",
}


def _op_code(op: dict) -> str:
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    return str(result.get("code") or op.get("reason") or err.get("code") or "")


def _clean_region(contact: dict, fallback: str = "") -> str:
    return format_contact_region(contact, fallback)


def _clean_gender(contact: dict) -> str:
    raw = contact.get("gender")
    if raw is None:
        raw = contact.get("sex")
    if raw in (1, "1", "male", "m", "M"):
        return "male"
    if raw in (2, "2", "female", "f", "F"):
        return "female"
    return ""


class ContactsWebMixin:
    """Single-contact profile & label editor Mini App routes mixed into `WebApp`."""

    def contact_link(self, wx_id: str, *, tab: str = "", signed: bool = False) -> str:
        """Mini App link (`?startapp=c_<eid>`) or signed HTTPS URL for a WeChat contact."""
        uid = str(wx_id or "").strip()
        tab_norm = "labels" if tab == "labels" else ""
        if uid and _CONTACT_ID_SAFE_RE.fullmatch(uid):
            eid = f"l_{uid}" if tab_norm == "labels" else f"u_{uid}"
        else:
            eid = f"x_{secrets.token_hex(8)}"
            while len(self._contact_entries) >= 500:
                self._contact_entries.popitem(last=False)
            self._contact_entries[eid] = (uid, tab_norm)
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={CONTACT_PREFIX}{eid}"
        sig = make_contact_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/contact/{quote(eid)}?sig={sig}"

    def _resolve_contact_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _CONTACT_ENTRY_RE.fullmatch(eid):
            return None
        if eid.startswith("u_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "")
        if eid.startswith("l_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "labels")
        if eid in self._contact_entries:
            self._contact_entries.move_to_end(eid)
            uid, tab = self._contact_entries[eid]
            return None if (not uid or is_group_id(uid)) else (uid, tab)
        return None

    def _contact_shell(self, eid: str, *, sig: str = "", embedded: bool = False) -> web.Response:
        resolved = self._resolve_contact_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_tab = resolved[1] if resolved is not None else ""
        return render_miniapp_shell(
            "contact.html",
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": init_tab,
                "embedded": embedded,
            },
        )

    async def _contact_page(self, request: web.Request) -> web.Response:
        return self._contact_shell(
            request.match_info["eid"], sig=request.query.get("sig", ""),
            embedded=request.query.get("embedded") == "1",
        )

    def _authorize_contact(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_contact_entry(eid) is None:
            return "好友资料链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或管理好友资料"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"c:{eid}", bot_token)) and not (
                sig and verify_contact_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return ""
        if sig and verify_contact_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开好友资料"

    def _build_moments_urls(self, wx_id: str, *, signed: bool = False) -> tuple[str, str]:
        """Return `(moments_link_url, same_origin_page_url)` for opening a contact's Moments album."""
        url = self.moments_link(author=wx_id)
        page_src = self.moments_link(author=wx_id, signed=signed) if signed else url
        if "?startapp=" in page_src:
            start_param = page_src.split("?startapp=", 1)[1]
            return url, f"{self.prefix}/?tgWebAppStartParam={start_param}&back=1"
        if page_src.startswith(self.base_url):
            rel = page_src[len(self.base_url):]
            sep = "&" if "?" in rel else "?"
            return url, f"{self.prefix}{rel}{sep}back=1"
        return url, ""

    def _seed_contact_cache(
        self,
        wx_id: str,
        contact: dict,
        *,
        only_complete: bool = False,
        preserve_existing: bool = False,
    ) -> None:
        """Store a contact record in the in-memory LRU cache.

        When `preserve_existing=True` (bulk directory seeding), already-cached hot contacts are
        updated in place and new contacts are inserted only while free capacity remains, avoiding
        LRU thrashing on large address books.
        """
        uid = str(wx_id or "").strip()
        if not uid or not isinstance(contact, dict) or is_group_id(uid):
            return
        prev_entry = self._contact_cache.get(uid)
        if preserve_existing and prev_entry is None and len(self._contact_cache) >= _CONTACT_CACHE_MAX:
            return
        if only_complete:
            # Directory list items are only seeded when they carry privacy metadata so profile editing stays accurate
            has_meta = bool(
                contact.get("privacyVersion")
                or contact.get("privacyUnavailable")
                or contact.get("relation") == "non_contact"
            )
            if not has_meta:
                return
        rec = dict(contact)
        if prev_entry is not None:
            prev_data = prev_entry[0]
            for k in ("_threadMuted", "_threadPinned", "_threadFolded"):
                if k not in rec and k in prev_data:
                    rec[k] = prev_data[k]
        self._contact_cache[uid] = (rec, time.monotonic())
        if not preserve_existing:
            self._contact_cache.move_to_end(uid)
            while len(self._contact_cache) > _CONTACT_CACHE_MAX:
                self._contact_cache.popitem(last=False)

    async def _refresh_contact_bg(self, wx_id: str) -> None:
        try:
            await self._get_contact_cached(wx_id, force=True)
        except Exception:
            log.debug("Background contact refresh failed for %s", wx_id, exc_info=True)

    async def _get_contact_cached(self, wx_id: str, *, force: bool = False) -> dict:
        """Read a contact profile using TTL cache, stale-while-revalidate, and singleflight coalescing."""
        now = time.monotonic()
        if not force:
            cached = self._contact_cache.get(wx_id)
            if cached is not None:
                data, ts = cached
                age = now - ts
                if age < _CONTACT_CACHE_TTL:
                    self._contact_cache.move_to_end(wx_id)
                    if age >= _CONTACT_CACHE_SOFT_TTL and wx_id not in self._contact_inflight:
                        self._spawn(self._refresh_contact_bg(wx_id))
                    return dict(data)

        task = None if force else self._contact_inflight.get(wx_id)
        if task is None:
            async def _fetch() -> dict:
                async def _safe_thread() -> dict:
                    try:
                        return await self.bridge.wx.thread(wx_id)
                    except WeChatError:
                        return {}

                c, th = await asyncio.gather(
                    self.bridge.wx.contact(wx_id),
                    _safe_thread(),
                )
                rec = dict(c)
                if isinstance(th, dict):
                    if isinstance(th.get("muted"), bool):
                        rec["_threadMuted"] = th["muted"]
                    if isinstance(th.get("pinned"), bool):
                        rec["_threadPinned"] = th["pinned"]
                    if "folded" in th:
                        rec["_threadFolded"] = bool(th.get("folded"))
                self._seed_contact_cache(wx_id, rec)
                return rec

            task = asyncio.create_task(_fetch())
            self._contact_inflight[wx_id] = task

            def _cleanup(t: asyncio.Task, k: str = wx_id) -> None:
                if self._contact_inflight.get(k) is t:
                    self._contact_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return dict(await asyncio.shield(task))

    async def _refresh_labels_bg(self) -> None:
        try:
            await self._fetch_all_contact_labels(force=True)
        except Exception:
            log.debug("Background labels refresh failed", exc_info=True)

    async def _fetch_all_contact_labels(self, *, force: bool = False) -> tuple[list[dict], bool, str]:
        """Return `(sorted_labels, refresh_pending, error_text)` with TTL caching & singleflight."""
        now = time.monotonic()
        if not force and self._labels_cache is not None:
            val, ts = self._labels_cache
            items_c, pending_c, err_c = val
            ttl = _LABELS_PENDING_TTL if pending_c else _LABELS_CACHE_TTL
            age = now - ts
            if age < ttl:
                if not pending_c and age >= _LABELS_CACHE_SOFT_TTL and self._labels_inflight is None:
                    self._spawn(self._refresh_labels_bg())
                return [dict(lb) for lb in items_c], pending_c, err_c

        task = None if force else self._labels_inflight
        if task is None:
            async def _fetch() -> tuple[list[dict], bool, str]:
                try:
                    data = await self.bridge.wx.contact_labels()
                except WeChatError as e:
                    return [], False, friendly(e.code)
                raw_items = _sort_labels(data.get("items") or [])
                items = [
                    {
                        "id": int(lb["id"]),
                        "name": str(lb.get("name") or f"#{lb['id']}"),
                        "sortOrder": int(lb.get("sortOrder") or 0),
                    }
                    for lb in raw_items
                ]
                res = (items, bool(data.get("refreshPending")), "")
                self._labels_cache = (res, time.monotonic())
                return res

            task = asyncio.create_task(_fetch())
            self._labels_inflight = task

            def _cleanup(t: asyncio.Task) -> None:
                if self._labels_inflight is t:
                    self._labels_inflight = None
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        items_r, pending_r, err_r = await asyncio.shield(task)
        return [dict(lb) for lb in items_r], pending_r, err_r

    async def prewarm_contact(self, wx_id: str, *, with_avatar: bool = False) -> None:
        """Warm contact profile, labels, and optionally avatar into RAM without blocking callers."""
        uid = str(wx_id or "").strip()
        if not uid or is_group_id(uid) or not getattr(self.bridge, "wx_ready", False):
            return
        coros = [self._get_contact_cached(uid), self._fetch_all_contact_labels()]
        if with_avatar:
            coros.append(self._get_history_avatar(uid))
        await asyncio.gather(*coros, return_exceptions=True)

    def maybe_prewarm_contact(self, wx_id: str) -> None:
        """Trigger background contact prewarm when live background caching is enabled."""
        if self._bg_prewarm_enabled and getattr(self.bridge, "wx_ready", False) and wx_id and not is_group_id(wx_id):
            self._spawn(self.prewarm_contact(wx_id, with_avatar=True))

    async def _build_contact_state(
        self,
        wx_id: str,
        eid: str,
        ticket: str,
        *,
        contact: dict | None = None,
        labels_override: list[dict] | None = None,
        remark_override: tuple[bool, str | None] = (False, None),
        description_override: tuple[bool, str | None] = (False, None),
        starred_override: tuple[bool, bool] = (False, False),
        blocked_override: tuple[bool, bool] = (False, False),
        folded_override: tuple[bool, bool] = (False, False),
        pinned_override: tuple[bool, bool] = (False, False),
        force_contact: bool = False,
        force_labels: bool = False,
        signed: bool = False,
    ) -> dict:
        if contact is None:
            contact, labels_tuple = await asyncio.gather(
                self._get_contact_cached(wx_id, force=force_contact),
                self._fetch_all_contact_labels(force=force_labels),
            )
        else:
            labels_tuple = await self._fetch_all_contact_labels(force=force_labels)
        all_labels, labels_refresh_pending, labels_error = labels_tuple

        nickname = str(contact.get("nickname") or "")
        raw_remark = str(contact.get("remark") or "")
        raw_desc = str(contact.get("description") or "")
        remark_pending = bool(contact.get("remarkPending"))
        if remark_override[0]:
            wanted = str(remark_override[1] or "")
            if raw_remark != wanted:
                raw_remark = wanted
                remark_pending = True
        if description_override[0]:
            wanted_desc = str(description_override[1] or "")
            if raw_desc != wanted_desc:
                raw_desc = wanted_desc
                remark_pending = True
        remark_image_rev = str(contact.get("remarkImageRevision") or "").strip()

        display_name = (
            raw_remark
            or (str(contact.get("displayName") or "") if not remark_override[0] else "")
            or nickname
            or wx_id
        )
        relation = str(contact.get("relation") or "")
        alias = str(contact.get("alias") or "")
        cached_regions = getattr(self.bridge, "_contact_card_regions", {})
        region = _clean_region(contact, cached_regions.get(wx_id, "") if isinstance(cached_regions, dict) else "")
        signature = str(contact.get("signature") or "").strip()
        gender = _clean_gender(contact)
        source_label = format_contact_source(contact)
        added_at = format_contact_added_at(contact)
        wecom_info = extract_wecom_profile(contact)

        raw_labels = contact.get("labels")
        contact_labels = [
            {"id": int(lb["id"]), "name": str(lb.get("name") or "")}
            for lb in (raw_labels if isinstance(raw_labels, list) else [])
            if isinstance(lb, dict) and lb.get("id") is not None and lb.get("name")
        ]
        shown_labels = labels_override if labels_override is not None else contact_labels
        labels_syncing = bool(
            labels_override is not None
            and {lb["id"] for lb in labels_override} != {lb["id"] for lb in contact_labels}
        )

        privacy_out: dict | None = None
        version = ""
        privacy_why = ""
        if relation != "non_contact":
            raw_priv = contact.get("privacy")
            if isinstance(raw_priv, dict):
                privacy_out = {k: bool(raw_priv.get(k)) for k in PRIVACY_FIELDS}
            version = str(contact.get("privacyVersion") or "")
            if not privacy_out and contact.get("privacyUnavailable"):
                privacy_why = friendly(contact["privacyUnavailable"])
        else:
            version = str(contact.get("privacyVersion") or "")

        moments_url = ""
        moments_page_url = ""
        if relation != "non_contact":
            moments_url, moments_page_url = self._build_moments_urls(wx_id, signed=signed)

        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        is_self = bool(self_id and wx_id == self_id)
        is_wecom = _is_openim(wx_id)
        cls_cat = (
            (contact.get("classification") or {}).get("category")
            if isinstance(contact.get("classification"), dict)
            else ""
        )
        can_add_friend = bool(
            relation == "non_contact"
            and not is_self
            and not is_group_id(wx_id)
            and wx_id not in _CARD_SYSTEM_IDS
            and not wx_id.endswith("@kefu.openim")
            and not (_is_official_account(contact) or _is_official_account(wx_id))
            and cls_cat != "system"
        )
        can_chat_settings = bool(relation != "non_contact" and not is_self)
        can_message = bool(relation != "non_contact" and not is_self)
        can_call = bool(
            relation != "non_contact"
            and not is_self
            and not is_group_id(wx_id)
            and wx_id != "filehelper"
            and not _is_official_account(wx_id)
        )
        has_voip = bool(self.bridge.voip_ready)
        dial_err = self.bridge._dial_unavailable(wx_id) if can_call else ""
        can_voice_now = bool(can_call and not dial_err)
        can_video_now = bool(
            can_voice_now
            and (
                self.bridge.voip_can_dial(False, video=True)
                if has_voip
                else self.can_dial(False, video=True)
            )
        )
        raw_muted = contact.get("_threadMuted")
        if not isinstance(raw_muted, bool):
            raw_muted = contact.get("muted")
        raw_pinned = contact.get("_threadPinned")
        if not isinstance(raw_pinned, bool):
            raw_pinned = contact.get("pinned")
        pinned_val = bool(raw_pinned)
        if pinned_override[0] and pinned_val != pinned_override[1]:
            pinned_val = pinned_override[1]
        raw_folded = contact.get("_threadFolded")
        folded_val = bool(raw_folded) if isinstance(raw_folded, bool) else False
        fold_syncing = False
        if folded_override[0] and folded_val != folded_override[1]:
            folded_val = folded_override[1]
            fold_syncing = True
        can_fold = bool(can_chat_settings)
        starred = bool(contact.get("starred"))
        blocked = bool(contact.get("blocked"))
        marks_syncing = False
        if starred_override[0] and starred != starred_override[1]:
            starred = starred_override[1]
            marks_syncing = True
        if blocked_override[0] and blocked != blocked_override[1]:
            blocked = blocked_override[1]
            marks_syncing = True
        can_mark = bool(relation == "friend" and version and not is_self)
        avatar_url = self._append_avatar_ver(
            f"{self.prefix}/contact/{quote(eid)}/avatar/{quote(wx_id, safe='')}?ticket={quote(ticket, safe='')}",
            wx_id,
        )
        remark_image_url = (
            f"{self.prefix}/contact/{quote(eid)}/remark-image?ticket={quote(ticket, safe='')}&v={quote(remark_image_rev, safe='')}"
            if remark_image_rev else ""
        )

        return {
            "contact": {
                "id": wx_id,
                "isWecom": is_wecom,
                "displayName": display_name,
                "displayNameRendered": replace_wx_emojis(display_name),
                "nickname": nickname,
                "nicknameRendered": replace_wx_emojis(nickname),
                "remark": raw_remark,
                "description": raw_desc,
                "remarkImageRevision": remark_image_rev,
                "remarkImageUrl": remark_image_url,
                "remarkPending": remark_pending,
                "alias": alias,
                "region": region,
                "signature": replace_wx_emojis(signature),
                "gender": gender,
                "source": source_label,
                "addedAt": added_at,
                "wecomInfo": wecom_info,
                "relation": relation,
                "relationLabel": _RELATION_LABELS.get(relation, relation),
                "avatarUrl": avatar_url,
                "muted": bool(raw_muted) if can_chat_settings else None,
                "pinned": pinned_val if can_chat_settings else None,
                "folded": folded_val if can_fold else None,
                "foldSyncing": fold_syncing,
                "canFold": can_fold,
                "starred": starred,
                "blocked": blocked,
                "marksSyncing": marks_syncing,
                "canStar": can_mark,
                "canBlock": can_mark,
                "canEditChatSettings": can_chat_settings,
                "canMessage": can_message,
                "canCall": can_call,
                "canVideoCall": bool(can_call and (can_video_now or not can_voice_now)),
                "nativeVoipCall": has_voip,
                "canAddFriend": can_add_friend,
                "privacy": privacy_out,
                "privacyVersion": version,
                "privacyUnavailable": privacy_why,
                "canEditRemark": bool(version),
                "canEditDescription": bool(relation != "non_contact" and version and not is_wecom),
                "canEditRemarkImage": bool(relation != "non_contact" and not is_wecom),
                "canEditLabels": bool(relation != "non_contact" and version and not is_wecom),
                "canRemove": bool(relation == "friend"),
                "labels": shown_labels,
                "labelsSyncing": labels_syncing,
                "momentsUrl": moments_url,
                "momentsPageUrl": moments_page_url,
                "autoRename": bool(self.bridge.cfg.bridge.auto_rename),
            },
            "allLabels": all_labels,
            "labelsRefreshPending": labels_refresh_pending,
            "labelsError": labels_error,
        }

    def _known_rooms_for_member(self, wx_id: str, *, explicit_group_id: str = "") -> list[str]:
        rooms: list[str] = []
        seen: set[str] = set()

        def _add(rid: str | None) -> None:
            r = str(rid or "").strip()
            if r and is_group_id(r) and r not in seen:
                seen.add(r)
                rooms.append(r)

        _add(explicit_group_id)
        for r in self._member_rooms.get(wx_id, ()):
            _add(r)
        for r in self._openim_rooms.get(wx_id, ()):
            _add(r)
        for tid, uid in list(getattr(self.bridge, "names", {}).keys()):
            if uid == wx_id:
                _add(tid)
        return rooms

    async def _follow_remark_rename(self, wx_id: str, remark: str | None) -> None:
        try:
            await self.bridge._await_remark(wx_id, remark, wait=4.0)
            try:
                cur = await self.bridge.wx.contact(wx_id)
                if cur.get("remarkPending") or (cur.get("remark") or None) != remark:
                    await self.bridge.wx.refresh_contact(wx_id)
                    cur = await self.bridge.wx.contact(wx_id)
                self._seed_contact_cache(wx_id, cur)
                self.invalidate_directory()
            except WeChatError:
                self.invalidate_contact(wx_id)
            self.bridge._forget_names(wx_id)
            await self.bridge.on_wx_profile_changed(wx_id, asked=True)
        except Exception:
            log.debug("Background remark rename follow failed for %s", wx_id, exc_info=True)

    async def _contact_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp
        init_data = str(payload.get("initData") or "")
        ticket_in = str(payload.get("ticket") or "")
        sig_in = str(payload.get("sig") or "")
        err = self._authorize_contact(
            eid,
            init_data=init_data,
            ticket=ticket_in,
            sig=sig_in,
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        resolved = self._resolve_contact_entry(eid)
        if resolved is None:
            raise RuntimeError("Contact entry unexpectedly unresolved after authorization")
        wx_id, _ = resolved
        ticket = make_stable_handoff_ticket(f"c:{eid}", self.bridge.cfg.telegram.bot_token, ticket_in)
        use_signed = should_sign_inapp_nav(init_data, sig_in, self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "get").strip()

        async def _contact_state(*args, **kwargs):
            return await self._build_contact_state(*args, signed=use_signed, **kwargs)

        try:
            if action == "set_description":
                desc_raw = str(payload.get("description") or "").strip()
                desc_val = desc_raw or None
                if desc_val and len(desc_val.encode("utf-8")) > _DESCRIPTION_MAX_BYTES:
                    return web.json_response(
                        {"error": f"描述太长了（最多 {_DESCRIPTION_MAX_BYTES} 字节）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                contact = await self.bridge.wx.contact(wx_id)
                current_desc = str(contact.get("description") or "").strip()
                if (desc_val or "") == current_desc:
                    self._seed_contact_cache(wx_id, contact)
                    state = await _contact_state(wx_id, eid, ticket, contact=contact)
                    return web.json_response(
                        {"ticket": ticket, "ok": True, "message": "描述没有变化", **state},
                        headers={"Cache-Control": "no-store"},
                    )
                op = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到资料版本，无法修改描述"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await self.bridge.wx.set_contact_description(wx_id, desc_val, version)
                    except WeChatError as e:
                        if e.status == 400 and e.code == "invalid_request":
                            return web.json_response(
                                {"error": "当前 agent-wechat 版本不支持设置联系人描述，请升级至 v4.15.0 及以上"},
                                status=400,
                                headers={"Cache-Control": "no-store"},
                            )
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    break
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)}, status=502, headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                fresh_contact = await self._get_contact_cached(wx_id, force=True)
                state = await _contact_state(
                    wx_id, eid, ticket, contact=fresh_contact, description_override=(True, desc_val),
                )
                msg = "已保存联系人描述" if desc_val else "已清除联系人描述"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_remark_image":
                try:
                    updated_contact = await self.bridge.wx.delete_contact_remark_image(wx_id)
                except WeChatError as e:
                    if e.status in (404, 405) and e.code in ("request_failed", "route_not_found", "method_not_allowed"):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本不支持备注图片，请升级至 v4.15.0 及以上"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    return web.json_response(
                        {"error": friendly(e.code)},
                        status=e.status if 400 <= e.status < 600 else 502,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                contact_obj = dict(updated_contact) if isinstance(updated_contact, dict) and updated_contact else None
                if contact_obj is not None:
                    contact_obj["remarkImageRevision"] = None
                    self._seed_contact_cache(wx_id, contact_obj)
                state = await _contact_state(wx_id, eid, ticket, contact=contact_obj, force_contact=contact_obj is None)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已移除备注图片", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_remark":
                remark_raw = str(payload.get("remark") or "").strip()
                remark = remark_raw or None
                contact = await self.bridge.wx.contact(wx_id)
                current = str(contact.get("remark") or "")
                if (remark or "") == current:
                    self._seed_contact_cache(wx_id, contact)
                    state = await _contact_state(wx_id, eid, ticket)
                    return web.json_response(
                        {"ticket": ticket, "ok": True, "message": "备注没有变化", **state},
                        headers={"Cache-Control": "no-store"},
                    )
                key = f"ct-remark-{secrets.token_hex(8)}"
                op: dict = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到资料版本，无法修改备注"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await self.bridge.wx.set_contact_remark(wx_id, remark, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-remark-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-remark-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                self._spawn(self._follow_remark_rename(wx_id, remark))
                state = await _contact_state(
                    wx_id, eid, ticket, remark_override=(True, remark), force_contact=True,
                )
                msg = "已保存备注" if remark else "已清除备注"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_mute":
                muted = bool(payload.get("muted"))
                prev_entry = self._contact_cache.get(wx_id)
                was_folded = bool(prev_entry[0].get("_threadFolded")) if prev_entry is not None else False
                op = await self.bridge.wx.set_thread_muted(wx_id, muted, f"ct-mute-{secrets.token_hex(8)}")
                if op.get("state") not in OP_OK:
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                if muted:
                    msg = "已开启消息免打扰"
                elif was_folded and state["contact"].get("folded") is False:
                    msg = "已关闭消息免打扰，已自动取消折叠"
                else:
                    msg = "已关闭消息免打扰"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_pin":
                pinned = bool(payload.get("pinned"))
                op = await self.bridge.wx.set_thread_pinned(wx_id, pinned, f"ct-pin-{secrets.token_hex(8)}")
                if op.get("state") not in OP_OK:
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                msg = "已置顶该聊天" if pinned else "已取消置顶"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_fold":
                folded = bool(payload.get("folded"))
                prev_entry = self._contact_cache.get(wx_id)
                was_pinned = bool(prev_entry[0].get("_threadPinned")) if prev_entry is not None else False
                op = await self.bridge.wx.set_thread_folded(wx_id, folded)
                if op.get("state") not in OP_OK:
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    if res_op.get("partial"):
                        self.invalidate_contact(wx_id)
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                ov_kw: dict[str, tuple[bool, bool]] = {}
                if _is_openim(wx_id):
                    ov_kw["folded_override"] = (True, folded)
                    if folded and was_pinned:
                        ov_kw["pinned_override"] = (True, False)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True, **ov_kw)
                if state["contact"].get("foldSyncing"):
                    msg = "已提交折叠设置，等待企业微信同步" if folded else "已提交取消折叠，等待企业微信同步"
                elif folded:
                    if was_pinned and state["contact"].get("pinned") is False:
                        msg = "已折叠到「折叠的群聊」，已自动取消置顶"
                    else:
                        msg = "已折叠到「折叠的群聊」"
                else:
                    msg = "已取消折叠"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action in ("set_starred", "set_blocked"):
                is_star = action == "set_starred"
                field = "starred" if is_star else "blocked"
                wanted = bool(payload.get(field))
                contact = await self.bridge.wx.contact(wx_id)
                if contact.get("relation") != "friend":
                    return web.json_response(
                        {"error": "只有微信好友支持此项设置"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if isinstance(contact.get(field), bool) and contact.get(field) is wanted:
                    self._seed_contact_cache(wx_id, contact)
                    state = await _contact_state(wx_id, eid, ticket)
                    if is_star:
                        msg = "已是星标朋友" if wanted else "未设为星标朋友"
                    else:
                        msg = "已在黑名单中" if wanted else "不在黑名单中"
                    return web.json_response(
                        {"ticket": ticket, "ok": True, "message": msg, **state},
                        headers={"Cache-Control": "no-store"},
                    )
                setter = (
                    self.bridge.wx.set_contact_starred if is_star else self.bridge.wx.set_contact_blocked
                )
                op = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到资料版本，无法修改"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await setter(wx_id, wanted, version)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                ov_kw = (
                    {"starred_override": (True, wanted)} if is_star else {"blocked_override": (True, wanted)}
                ) if _is_openim(wx_id) else {}
                state = await _contact_state(wx_id, eid, ticket, force_contact=True, **ov_kw)
                if state["contact"].get("marksSyncing"):
                    if is_star:
                        msg = "已提交星标设置，等待企业微信同步" if wanted else "已提交取消星标，等待企业微信同步"
                    else:
                        msg = "已提交加入黑名单，等待企业微信同步" if wanted else "已提交移出黑名单，等待企业微信同步"
                elif is_star:
                    msg = "已设为星标朋友" if wanted else "已取消星标朋友"
                else:
                    msg = "已加入黑名单" if wanted else "已移出黑名单"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_privacy":
                field = str(payload.get("field") or "").strip()
                raw_priv_in = payload.get("privacy")
                if field and field not in PRIVACY_FIELDS:
                    return web.json_response(
                        {"error": "无效的权限字段"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if not field and not isinstance(raw_priv_in, dict):
                    return web.json_response(
                        {"error": "缺少权限修改参数"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                contact = await self.bridge.wx.contact(wx_id)
                key = f"ct-privacy-{secrets.token_hex(8)}"
                op = {}
                for attempt in range(2):
                    cur_priv = contact.get("privacy")
                    version = str(contact.get("privacyVersion") or "")
                    if not isinstance(cur_priv, dict) or not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到和 TA 的权限设置"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    if field:
                        desired = {k: bool(cur_priv.get(k)) for k in PRIVACY_FIELDS}
                        desired[field] = bool(payload.get("value"))
                    else:
                        desired = {k: bool(raw_priv_in.get(k, cur_priv.get(k))) for k in PRIVACY_FIELDS}
                    if desired["chatsOnly"]:
                        desired = dict(CHATS_ONLY)
                    try:
                        op = await self.bridge.wx.update_contact_privacy(wx_id, desired, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-privacy-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-privacy-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已更新朋友权限", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "save_labels":
                if _is_openim(wx_id):
                    return web.json_response(
                        {"error": friendly("wecom_labels_unsupported")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                raw_ids = payload.get("labelIds")
                if not isinstance(raw_ids, list):
                    return web.json_response(
                        {"error": "标签列表参数无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                label_ids: list[int] = []
                seen_ids: set[int] = set()
                for x in raw_ids:
                    if isinstance(x, bool) or not isinstance(x, int):
                        return web.json_response(
                            {"error": "标签 ID 无效"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    if x not in seen_ids:
                        seen_ids.add(x)
                        label_ids.append(x)

                contact = await self.bridge.wx.contact(wx_id)
                key = f"ct-labels-{secrets.token_hex(8)}"
                op = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if contact.get("relation") == "non_contact" or not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂不支持修改该联系人的标签"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await self.bridge.wx.set_contact_labels(wx_id, label_ids, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-labels-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-labels-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )

                self.invalidate_contact(wx_id)
                all_labels, _, _ = await self._fetch_all_contact_labels()
                by_id = {lb["id"]: lb["name"] for lb in all_labels}
                saved_labels = [{"id": lid, "name": by_id.get(lid, f"#{lid}")} for lid in label_ids]
                state = await _contact_state(
                    wx_id, eid, ticket, labels_override=saved_labels, force_contact=True,
                )
                msg = "已更新好友标签" if saved_labels else "已清空好友标签"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "refresh_labels":
                op = await self.bridge.wx.refresh_contact_labels()
                notice = ""
                if op.get("state") not in OP_OK:
                    notice = f"刷新未完成：{op_error(op)}"
                self.invalidate_labels()
                state = await _contact_state(wx_id, eid, ticket, force_labels=True)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": not notice,
                        "message": notice or "已从微信刷新标签",
                        **state,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "create_label":
                name, v_err = validate_label_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.create_contact_label(name)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                created_id = res.get("id")
                created_name = str(res.get("name") or name)
                reused = bool(res.get("reused"))
                self.invalidate_labels()
                state = await _contact_state(wx_id, eid, ticket, force_labels=True)
                if created_id is None:
                    hit = next((lb for lb in state["allLabels"] if lb["name"] == created_name), None)
                    created_id = hit["id"] if hit else None
                msg = f"标签「{created_name}」已存在" if reused else f"已新建标签「{created_name}」"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "message": msg,
                        "createdLabel": (
                            {"id": int(created_id), "name": created_name, "reused": reused}
                            if created_id is not None else None
                        ),
                        **state,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "rename_label":
                raw_lid = payload.get("labelId")
                if isinstance(raw_lid, bool) or not isinstance(raw_lid, int):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                new_name, v_err = validate_label_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.rename_contact_label(raw_lid, new_name)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True, force_labels=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": f"已重命名为「{new_name}」", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_label":
                raw_lid = payload.get("labelId")
                if isinstance(raw_lid, bool) or not isinstance(raw_lid, int):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.delete_contact_label(raw_lid)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True, force_labels=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除标签", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "open_chat":
                existed = self.bridge._dest_for_thread(wx_id) is not None
                fallback_name = str(payload.get("name") or "").strip() or wx_id
                if not existed:
                    try:
                        thread = await self.bridge.wx.thread(wx_id)
                    except WeChatError:
                        thread = {
                            "id": wx_id,
                            "kind": "direct",
                            "displayName": fallback_name,
                        }
                        if _is_official_account(wx_id):
                            thread["classification"] = {"category": "business"}
                    chat = await self.bridge.ensure_chat(thread)
                    if chat is None:
                        if getattr(self.bridge, "_needs_manual_group_bind", lambda _t: False)(thread):
                            owner_id = self.bridge.owner_id
                            title_hint = self.bridge._title(await self.bridge._named_thread(thread))
                            if owner_id is not None:
                                bind_text = (
                                    f"➕ <b>为「{_esc(title_hint)}」绑定 Telegram 群</b>\n<code>{_esc(wx_id)}</code>\n\n"
                                    "请点击下方按钮新建或选择一个 Telegram 群（选定后会自动改群名并同步微信头像）："
                                )
                                await self.bridge.bot.send_message(
                                    owner_id,
                                    bind_text,
                                    parse_mode="html",
                                    buttons=self.bridge._bind_group_buttons(wx_id, title_hint),
                                )
                                await self.bridge._prompt_request_chat(owner_id, wx_id, title_hint, thread)
                            return web.json_response(
                                {
                                    "ticket": ticket,
                                    "needsBind": True,
                                    "message": "已把建群/绑群按钮发到机器人私聊，请返回私聊选择群组",
                                },
                                headers={"Cache-Control": "no-store"},
                            )
                        noun = self.bridge._thread_noun(wx_id, thread)
                        return web.json_response(
                            {"error": f"暂时无法自动建立 Telegram {noun}"},
                            status=502,
                            headers={"Cache-Control": "no-store"},
                        )
                jump = await self.bridge._chat_jump_url(wx_id)
                noun = self.bridge._thread_noun(wx_id)
                title = self.bridge._link_title(wx_id) or fallback_name
                return web.json_response(
                    {
                        "ticket": ticket,
                        "chatUrl": jump or "",
                        "existed": existed,
                        "title": title,
                        "message": (
                            f"已打开 {title}" if jump
                            else f"已建立 Telegram {noun}「{title}」，请在 Telegram 聊天列表中打开"
                        ),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "start_call":
                call_type = "video" if str(payload.get("callType") or "").strip().lower() == "video" else "voice"
                is_video = call_type == "video"
                if why := self.bridge._dial_unavailable(wx_id):
                    plain = re.sub(r"<[^>]+>", "", why)
                    return web.json_response(
                        {"error": plain},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                has_voip = bool(self.bridge.voip_ready)
                if has_voip:
                    if is_video and not self.bridge.voip_can_dial(False, video=True):
                        return web.json_response(
                            {"error": "当前 agent-wechat 或编码环境不支持原生视频通话，请改用语音通话"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    if self.bridge._active_voip_call is not None:
                        return web.json_response(
                            {"error": "当前已有正在进行的原生通话，请挂断后再试"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                elif is_video and not self.can_dial(False, video=True):
                    return web.json_response(
                        {"error": "当前 agent-wechat 不支持发起微信视频通话，请改用语音通话"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                name = str(payload.get("name") or "").strip() or self.bridge._link_title(wx_id) or wx_id
                try:
                    name = await self.bridge._thread_name(wx_id)
                except Exception:
                    pass
                for old in list(self.bridge._dial_requests.values()):
                    if (
                        old.get("live")
                        and old.get("thread_id") == wx_id
                        and not old.get("dialing")
                        and not old.get("invite_call")
                    ):
                        await self.bridge._close_dial_request(old, "⚪ 已发起新的呼叫，此链接已失效")
                while len(self.bridge._dial_requests) > 50:
                    self.bridge._dial_requests.pop(next(iter(self.bridge._dial_requests)))
                req = {
                    "dial_id": secrets.token_hex(6),
                    "kind": "direct",
                    "call_type": call_type,
                    "contact_id": wx_id,
                    "thread_id": wx_id,
                    "name": name,
                    "chat_id": None,
                    "msg_id": None,
                    "cmd_msg_id": None,
                    "bot_cmd_msg_id": None,
                    "status_text": (
                        "点击下方按钮，话务小号将立即回拨你的 Telegram，接听即拨出"
                        if has_voip
                        else "点击下方按钮，在通话页面授权设备后拨出"
                    ),
                    "live": True,
                    "dialing": False,
                    "call_id": None,
                    "expire_task": None,
                }
                self.bridge._dial_requests[req["dial_id"]] = req
                exp_task = asyncio.create_task(self.bridge._expire_dial(req))
                req["expire_task"] = exp_task
                self.bridge._notice_tasks.add(exp_task)
                exp_task.add_done_callback(self.bridge._notice_tasks.discard)
                if has_voip:
                    from ..voip import VoipCallError

                    try:
                        await self.bridge.start_voip_dial(req, video=is_video)
                    except VoipCallError as e:
                        await self.bridge._close_dial_request(req, f"⚠️ 原生回拨失败：{e}")
                        return web.json_response(
                            {"error": str(e)},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "callType": call_type,
                            "nativeVoip": True,
                            "closeApp": True,
                            "message": "正在通过原生通话回拨你的 Telegram，请接听…",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                call_token = self.token_for_dial(req, video=is_video)
                page_url = f"{self.prefix}/call/{quote(call_token, safe='')}"
                if self.app_name:
                    handoff = make_handoff_ticket(call_token, self.bridge.cfg.telegram.bot_token)
                    page_url = f"{page_url}?h={quote(handoff, safe='')}"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "callType": call_type,
                        "pageUrl": page_url,
                        "callUrl": self.link(call_token),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "discover_add":
                manual_query = str(payload.get("query") or "").strip()
                explicit_gid = str(payload.get("groupId") or "").strip()
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                contact: dict = {}
                if not manual_query:
                    contact = await self._get_contact_cached(wx_id, force=True)
                    cls_cat = (
                        (contact.get("classification") or {}).get("category")
                        if isinstance(contact.get("classification"), dict)
                        else ""
                    )
                    if (
                        (self_id and wx_id == self_id)
                        or is_group_id(wx_id)
                        or wx_id in _CARD_SYSTEM_IDS
                        or wx_id.endswith("@kefu.openim")
                        or _is_official_account(contact)
                        or _is_official_account(wx_id)
                        or cls_cat == "system"
                    ):
                        return web.json_response(
                            {"error": "暂不支持添加该联系人"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    if contact.get("relation") == "friend":
                        state = await _contact_state(wx_id, eid, ticket, contact=contact)
                        return web.json_response(
                            {
                                "ticket": ticket,
                                "alreadyFriend": True,
                                "message": "对方已经是你的好友了",
                                **state,
                            },
                            headers={"Cache-Control": "no-store"},
                        )

                rooms = self._known_rooms_for_member(wx_id, explicit_group_id=explicit_gid)
                chatrooms = [r for r in rooms if r.endswith("@chatroom")]
                chatroom_id = chatrooms[0] if chatrooms else None

                res: dict | None = None
                used_query = manual_query or wx_id
                try:
                    if manual_query:
                        if _is_openim(manual_query):
                            res = await self.bridge._discover_contact_with_context(
                                manual_query,
                                group_id=chatroom_id if manual_query == wx_id else None,
                            )
                        else:
                            res = await self.bridge.wx.discover_contact(manual_query)
                    elif _is_openim(wx_id):
                        used_query = wx_id
                        if chatroom_id is not None:
                            last_err: WeChatError | None = None
                            for rid in chatrooms[:3]:
                                try:
                                    res = await self.bridge._discover_contact_with_context(wx_id, group_id=rid)
                                    last_err = None
                                    break
                                except WeChatError as e:
                                    if e.code not in ("contact_discovery_rejected", "wecom_context_required"):
                                        raise
                                    last_err = e
                            if res is None and last_err is not None:
                                raise last_err
                        else:
                            res = await self.bridge._discover_contact_with_context(wx_id)
                    else:
                        alias = str(contact.get("alias") or "").strip()
                        if not alias and rooms:
                            for rid in rooms[:2]:
                                try:
                                    mem = await self.bridge.wx.group_member(rid, wx_id)
                                except WeChatError:
                                    mem = None
                                if isinstance(mem, dict):
                                    m_alias = str(mem.get("alias") or "").strip()
                                    if m_alias:
                                        alias = m_alias
                                        break
                        candidates = [alias, wx_id] if (alias and alias != wx_id) else [wx_id]
                        best_res: dict | None = None
                        best_query = candidates[0]
                        last_disc_err: WeChatError | None = None
                        for idx, cand in enumerate(candidates):
                            used_query = cand
                            try:
                                cur_res = await self.bridge.wx.discover_contact(cand)
                            except WeChatError as e:
                                if e.code == "contact_discovery_rejected" and idx + 1 < len(candidates):
                                    last_disc_err = e
                                    continue
                                if best_res is not None and e.code == "contact_discovery_rejected":
                                    break
                                raise
                            if best_res is None:
                                best_res = cur_res
                                best_query = cand
                            c_req = cur_res.get("request") if isinstance(cur_res.get("request"), dict) else None
                            has_actionable = bool(
                                cur_res.get("recipientRef")
                                or cur_res.get("contactId")
                                or (c_req and c_req.get("direction") == "incoming" and c_req.get("actionable"))
                            )
                            if has_actionable:
                                best_res = cur_res
                                best_query = cand
                                break
                        if best_res is not None:
                            res = best_res
                            used_query = best_query
                        elif last_disc_err is not None:
                            raise last_disc_err
                except WeChatError as e:
                    if e.code in (
                        "contact_discovery_rejected",
                        "wecom_context_required",
                        "invalid_contact_input",
                        "ordinary_group_required",
                    ):
                        if e.code == "contact_discovery_rejected" and not manual_query and not _is_openim(used_query):
                            helpful_msg = (
                                "微信拒绝了自动查找（对方可能未设置可搜索微信号或关闭了「通过微信号添加我」，"
                                "且当前 agent-wechat 暂不支持直接通过普通群聊来源添加好友）。"
                                "如知道对方微信号，可在下方手动输入搜索。"
                            )
                        elif e.code == "wecom_context_required":
                            helpful_msg = (
                                "查找该企业微信成员需要普通群聊（@chatroom）上下文，"
                                "请从对应群聊的成员列表重新进入后再试。"
                            )
                        else:
                            helpful_msg = friendly(e.code)
                        return web.json_response(
                            {
                                "ticket": ticket,
                                "discovery": {
                                    "ok": False,
                                    "query": used_query,
                                    "manual": bool(manual_query),
                                    "isWecom": _is_openim(used_query),
                                    "errorCode": e.code,
                                    "error": helpful_msg,
                                },
                            },
                            headers={"Cache-Control": "no-store"},
                        )
                    raise

                res = res or {}
                req = res.get("request") if isinstance(res.get("request"), dict) else None
                cid = str(res.get("contactId") or "").strip()
                ref = str(res.get("recipientRef") or "").strip()
                peer_id = str((req or {}).get("peerId") or cid or "").strip()
                d_name = str(
                    res.get("displayName")
                    or (req or {}).get("displayName")
                    or used_query
                ).strip()
                source = str(
                    res.get("source")
                    or ("wecom" if (_is_openim(used_query) or _is_openim(cid) or _is_openim(peer_id)) else "wechat")
                ).strip() or "wechat"
                res_is_wecom = source == "wecom"
                disc_out = {
                    "ok": True,
                    "query": used_query,
                    "manual": bool(manual_query),
                    "displayName": d_name,
                    "displayNameRendered": replace_wx_emojis(d_name),
                    "contactId": cid,
                    "recipientRef": ref,
                    "source": source,
                    "isWecom": res_is_wecom,
                    "request": {
                        "id": str(req.get("id") or ""),
                        "peerId": str(req.get("peerId") or ""),
                        "isWecom": _is_openim(str(req.get("peerId") or "")),
                        "direction": str(req.get("direction") or ""),
                        "state": str(req.get("state") or ""),
                        "actionable": bool(req.get("actionable")),
                        "message": one_line(req.get("message"), 160),
                        "when": ago(req.get("updatedAt")),
                    } if req else None,
                }
                resp_disc: dict = {"ticket": ticket, "discovery": disc_out}
                if cid and (not manual_query or cid == wx_id):
                    self.invalidate_contact(wx_id)
                    state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                    resp_disc.update({
                        "alreadyFriend": True,
                        "message": "对方已经是你的好友了",
                        **state,
                    })
                return web.json_response(resp_disc, headers={"Cache-Control": "no-store"})

            if action == "send_friend_request":
                ref = str(payload.get("recipientRef") or "").strip()
                greeting = str(payload.get("greeting") or "").strip()
                chats_only = bool(payload.get("chatsOnly"))
                manual = bool(payload.get("manual"))
                is_wecom = (
                    bool(payload.get("isWecom"))
                    or str(payload.get("source") or "").strip() == "wecom"
                    or (not manual and _is_openim(wx_id))
                )
                if not ref:
                    return web.json_response(
                        {"error": "搜索结果已过期，请重新查找"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if chats_only and is_wecom:
                    return web.json_response(
                        {"error": friendly("wecom_privacy_unsupported")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if len(greeting) > 300:
                    return web.json_response(
                        {"error": "验证消息过长（最多 300 字）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                mode = "chats_only" if chats_only else "plain"
                key = f"ct-fr-send-{_digest(ref)}-{mode}"
                op = await self.bridge.wx.send_contact_request(
                    ref, greeting, key, CHATS_ONLY if chats_only else None,
                )
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": f"发送好友请求失败：{op_error(op)}"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_directory()
                result = op.get("result") if isinstance(op.get("result"), dict) else {}
                wecom_outcome = str(result.get("wecomOutcome") or "").strip()
                if wecom_outcome == "added":
                    self.bridge._forget_names(wx_id)
                    self.invalidate_contact(wx_id)
                    state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "wecomOutcome": "added",
                            "addedContactId": str(result.get("contactId") or result.get("peerId") or "").strip(),
                            "message": "已直接添加为企业微信联系人",
                            **state,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                resp_send: dict = {
                    "ticket": ticket,
                    "ok": True,
                    "requestSent": True,
                    "message": "已发送好友请求（仅聊天）" if chats_only else "已发送好友请求",
                }
                if wecom_outcome:
                    resp_send["wecomOutcome"] = wecom_outcome
                return web.json_response(resp_send, headers={"Cache-Control": "no-store"})

            if action == "accept_friend_request":
                rid = str(payload.get("requestId") or "").strip()
                chats_only = bool(payload.get("chatsOnly"))
                if not rid:
                    return web.json_response(
                        {"error": "好友请求 ID 无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                req = await self.bridge.wx.contact_request(rid)
                if not req.get("actionable") or req.get("state") == "contact":
                    self.invalidate_contact(wx_id)
                    self.invalidate_directory()
                    state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "message": "对方已经是你的微信好友或请求已处理",
                            **state,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                peer = str(req.get("peerId") or "").strip()
                if chats_only and _is_openim(peer):
                    return web.json_response(
                        {"error": friendly("wecom_privacy_unsupported")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                version = str(req.get("version") or "")
                mode = "chats_only" if chats_only else "plain"
                key = f"ct-fr-accept-{_digest(rid, version)}-{mode}"
                op = await self.bridge.wx.accept_contact_request(
                    rid, version, key, CHATS_ONLY if chats_only else None,
                )
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": f"通过好友请求失败：{op_error(op)}"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                self.invalidate_directory()
                state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "message": "已通过好友请求（仅聊天）" if chats_only else "已通过好友请求",
                        **state,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "remove_contact":
                key = f"ct-remove-{secrets.token_hex(8)}"
                op = await self.bridge.wx.remove_contact(wx_id, key)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                state = await _contact_state(wx_id, eid, ticket, force_contact=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除微信好友", **state},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "get" (with optional live refresh or pending-sync reconciliation)
            notice = ""
            want_refresh = bool(payload.get("refresh"))
            want_reconcile = bool(payload.get("reconcile"))
            if want_refresh:
                try:
                    op = await self.bridge.wx.refresh_contact(wx_id)
                    if op.get("state") not in OP_OK:
                        notice = f"向微信刷新未完成：{op_error(op)}"
                except WeChatError as e:
                    notice = f"向微信刷新失败：{friendly(e.code)}"
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                self.invalidate_labels()
                try:
                    await self._get_history_avatar(wx_id, force_refresh=True)
                except Exception:
                    log.debug("Contact refresh avatar fetch failed for %s", wx_id, exc_info=True)
            if want_reconcile and not want_refresh:
                contact_obj = await self._get_contact_cached(wx_id, force=True)
                if contact_obj.get("remarkPending"):
                    try:
                        await self.bridge.wx.refresh_contact(wx_id)
                        self.bridge._forget_names(wx_id)
                        self.invalidate_contact(wx_id)
                        contact_obj = await self._get_contact_cached(wx_id, force=True)
                    except WeChatError:
                        pass
                state = await _contact_state(wx_id, eid, ticket, contact=contact_obj)
            else:
                state = await _contact_state(
                    wx_id, eid, ticket, force_contact=want_refresh, force_labels=want_refresh,
                )
            resp: dict = {"ticket": ticket, **state}
            if notice:
                resp["notice"] = notice
            elif want_refresh:
                resp["message"] = "已从微信刷新资料"
            return web.json_response(resp, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": friendly(e.code)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _contact_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        resolved = self._resolve_contact_entry(eid)
        if resolved is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if uid != resolved[0]:
            return web.Response(status=403, text="forbidden")
        got = await self._get_history_avatar(uid)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return cached_binary_response(request, raw, content_type, cache_control="private, max-age=300")

    async def _contact_remark_image(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        resolved = self._resolve_contact_entry(eid)
        if resolved is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        wx_id = resolved[0]
        try:
            got = await self.bridge.wx.contact_remark_image(wx_id)
        except WeChatError as e:
            return web.Response(status=e.status if 400 <= e.status < 600 else 502, text=friendly(e.code))
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type, etag = got
        ver = str(request.query.get("v") or etag).strip()
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=120"
        return cached_binary_response(request, raw, content_type, cache_control=cache_ctl)

    async def _contact_set_remark_image(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        init_data = str(request.headers.get("X-Contact-Init-Data") or "")
        ticket_in = str(request.headers.get("X-Contact-Ticket") or request.query.get("ticket") or "")
        sig_in = str(request.headers.get("X-Contact-Sig") or request.query.get("sig") or "")
        err = self._authorize_contact(eid, init_data=init_data, ticket=ticket_in, sig=sig_in)
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )
        resolved = self._resolve_contact_entry(eid)
        if resolved is None:
            return web.json_response({"error": "入口无效"}, status=404, headers={"Cache-Control": "no-store"})
        wx_id = resolved[0]

        async with self._upload_sem:
            raw, read_err = await read_bounded_upload(
                request,
                max_bytes=_REMARK_IMAGE_MAX_BYTES,
                too_large_error="备注图片超过 10 MB 大小限制",
                empty_error="上传的备注图片为空",
            )
            if read_err is not None:
                return read_err
            if raw is None:
                raise RuntimeError("Uploaded remark image payload unexpectedly missing")
            mime = _sniff_upload_image_mime(raw)
            if mime is None:
                return web.json_response(
                    {"error": friendly("invalid_contact_remark_image")},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            try:
                updated = await self.bridge.wx.upload_contact_remark_image(wx_id, raw, content_type=mime)
            except WeChatError as e:
                if e.status in (404, 405) and e.code in ("request_failed", "route_not_found", "method_not_allowed"):
                    return web.json_response(
                        {"error": "当前 agent-wechat 版本不支持备注图片，请升级至 v4.15.0 及以上"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                return web.json_response(
                    {"error": friendly(e.code)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )

        self.invalidate_contact(wx_id)
        ticket = make_stable_handoff_ticket(f"c:{eid}", self.bridge.cfg.telegram.bot_token, ticket_in)
        use_signed = should_sign_inapp_nav(init_data, sig_in, self.bridge.cfg.telegram.bot_token)
        contact_obj = dict(updated) if isinstance(updated, dict) and updated else None
        if contact_obj is not None:
            self._seed_contact_cache(wx_id, contact_obj)
        state = await self._build_contact_state(
            wx_id, eid, ticket, contact=contact_obj, force_contact=contact_obj is None, signed=use_signed,
        )
        return web.json_response(
            {"ticket": ticket, "ok": True, "message": "已更新备注图片", **state},
            headers={"Cache-Control": "no-store"},
        )
