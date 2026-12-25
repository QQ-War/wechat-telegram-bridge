"""WeChat Favorites Mini App viewer, search, detail enrichment, media proxy, and rich note RPC."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from .. import stickers
from ..emojis import replace_wx_emojis
from ..favorites import (
    FAV_ERRORS,
    FAV_NOTE_FILE_MAX_BYTES,
    FAV_NOTE_IMAGE_MAX_BYTES,
    FAV_TEXT_MAX_BYTES,
    _describe_fav_add,
    _describe_fav_change,
    _fav_api_error,
    _fav_preview_title,
    _fav_type_meta,
    extract_fav_note_info,
    fav_note_abstract,
    fav_note_html_byte_len,
    parse_fav_note_html,
    validate_fav_note_blocks,
    validate_fav_note_text,
    validate_fav_tag_name,
)
from ..favorites import _fmt_bytes as _fmt_fav_bytes
from ..formatting import MEDIA_REASONS
from ..wechat import Media, WeChatError, is_group_id, select_streamable_video_asset
from .auth import (
    FAVORITES_PREFIX,
    make_favorites_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_favorites_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .media import _content_disposition_attachment, _sniff_web_image_mime, cached_binary_response
from .reader import extract_markdown_urls

log = logging.getLogger(__name__)

_FAV_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_FAV_TYPE_RE = re.compile(r"^[a-z_]{1,24}$")
_FAV_DATA_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_FAV_CAT_ORDER = (
    "starred",
    "mini_program",
    "media",
    "link",
    "note",
    "file",
    "chat_history",
    "location",
    "music",
    "voice",
    "channels",
)
_FAV_CAT_SET = frozenset(_FAV_CAT_ORDER)
_FAV_JSON_MAX_BYTES = 768 * 1024
_FAV_NOTE_SUMMARY_CACHE_MAX = 256
_FAV_NOTE_FULL_TEXT_CACHE_MAX = 64
_FAV_NOTE_HYDRATE_MAX = 20
_FAV_PREVIEW_CACHE_MAX = 256
_FAV_PREVIEW_HYDRATE_MAX = 16
_FAV_NOTE_HTML_CACHE_MAX = 64
_FAV_MEDIA_CACHE_MAX_ITEMS = 64
_FAV_MEDIA_CACHE_MAX_BYTES = 8 * 1024 * 1024
_FAV_MEDIA_CACHE_ITEM_MAX_BYTES = 2 * 1024 * 1024
_FAV_MEDIA_CACHE_TTL = 600.0
_FAV_MEDIA_DOWNLOAD_MAX_BYTES = 250 * 1024 * 1024
_FAV_UPLOAD_MEM_MAX = 4 * 1024 * 1024
_FAV_TICKET_BUCKET_SEC = 600
_FAV_TICKET_MIN_REMAIN = 300.0
_FAV_AVAIL_TYPES_TTL = 60.0


def _apply_emojis_to_note_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a copy of sanitized note AST nodes with `[WeChat]` emoji codes replaced for display."""
    out: list[dict[str, Any]] = []
    for n in nodes:
        ntype = n.get("type")
        if ntype == "text":
            out.append({"type": "text", "text": replace_wx_emojis(str(n.get("text") or ""))})
        elif ntype == "el":
            item: dict[str, Any] = {
                "type": "el",
                "tag": n.get("tag"),
                "children": _apply_emojis_to_note_nodes(n.get("children") or []),
            }
            if n.get("href"):
                item["href"] = n["href"]
            out.append(item)
        else:
            out.append(dict(n))
    return out


def _safe_fav_filename(raw: str, fallback: str) -> str:
    name = Path(str(raw or "").strip()).name
    name = re.sub(r"[\x00-\x1f\x7f<>:\"/\\|?*]+", "_", name).strip(". ")
    return name[:160] or fallback


def _fav_cat_id(ftype: str | None) -> str:
    t = str(ftype or "").strip()
    if t in ("image", "video", "sight"):
        return "media"
    return t if t in _FAV_CAT_SET else ""


def _format_fav_cn_date(ts: object, *, include_time: bool = False) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    if include_time:
        return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour:02d}:{dt.minute:02d}"
    return f"{dt.year}年{dt.month}月{dt.day}日"


class FavoritesWebMixin:
    """WeChat Favorites Mini App routes mixed into `WebApp`."""

    def favorites_link(
        self, *, fav_id: int | None = None, tag: int | None = None, fav_type: str = "", signed: bool = False,
    ) -> str:
        """Mini App link (`?startapp=f_<eid>`) or signed HTTPS URL for WeChat Favorites."""
        if fav_id is not None:
            eid = f"i_{int(fav_id)}"
        elif tag is not None:
            eid = f"t_{int(tag)}"
        elif fav_type and _FAV_TYPE_RE.fullmatch(fav_type):
            eid = f"k_{fav_type}"
        else:
            eid = "list"
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={FAVORITES_PREFIX}{eid}"
        sig = make_favorites_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/favorites/{quote(eid)}?sig={sig}"

    @staticmethod
    def _resolve_favorites_entry(eid: str) -> tuple[int | None, int | None, str] | None:
        if not eid or not _FAV_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "list":
            return None, None, ""
        if eid.startswith("i_") and eid[2:].isdigit():
            return int(eid[2:]), None, ""
        if eid.startswith("t_") and eid[2:].isdigit():
            return None, int(eid[2:]), ""
        if eid.startswith("k_") and _FAV_TYPE_RE.fullmatch(eid[2:]):
            return None, None, eid[2:]
        return None

    def _favorites_shell(self, eid: str, *, sig: str = "") -> web.Response:
        resolved = self._resolve_favorites_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_fid, init_tag, init_type = resolved if resolved is not None else (None, None, "")
        return render_miniapp_shell(
            "favorites.html",
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialFavId": init_fid,
                "initialTag": init_tag,
                "initialType": init_type,
            },
            allow_media=True,
        )

    async def _favorites_page(self, request: web.Request) -> web.Response:
        return self._favorites_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_favorites(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_favorites_entry(eid) is None:
            return "收藏夹链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以浏览收藏夹"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"f:{eid}", bot_token)) and not (
                sig and verify_favorites_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"f:{eid}", bot_token):
            return ""
        if sig and verify_favorites_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开收藏夹"

    def _stable_favorites_ticket(self, eid: str, existing: str = "") -> str:
        """Keep handoff tickets stable across requests while rotating at least 5 minutes before expiry."""
        return make_stable_handoff_ticket(
            f"f:{eid}",
            self.bridge.cfg.telegram.bot_token,
            existing,
            bucket_secs=_FAV_TICKET_BUCKET_SEC,
            min_remain=_FAV_TICKET_MIN_REMAIN,
        )

    def _note_fav_allowed_item(self, eid: str, fid: int, data_id: str, meta: dict[str, Any]) -> None:
        if not eid or fid <= 0 or not data_id:
            return
        bucket = self._fav_allowed_items.get(eid)
        if bucket is None:
            bucket = {}
            self._fav_allowed_items[eid] = bucket
        bucket[(int(fid), str(data_id))] = dict(meta)
        if len(bucket) > 512:
            for k in list(bucket.keys())[: len(bucket) - 512]:
                bucket.pop(k, None)
        self._fav_allowed_items.move_to_end(eid)
        while len(self._fav_allowed_items) > 256:
            self._fav_allowed_items.popitem(last=False)

    def _note_fav_allowed_channel(self, eid: str, fid: int) -> None:
        if not eid or fid <= 0:
            return
        bucket = self._fav_allowed_channels.get(eid)
        if bucket is None:
            bucket = set()
            self._fav_allowed_channels[eid] = bucket
        bucket.add(int(fid))
        self._fav_allowed_channels.move_to_end(eid)
        while len(self._fav_allowed_channels) > 256:
            self._fav_allowed_channels.popitem(last=False)

    def _note_fav_allowed_upload(self, eid: str, source_id: str, meta: dict[str, Any]) -> None:
        if not eid or not source_id:
            return
        bucket = self._fav_allowed_uploads.get(eid)
        if bucket is None:
            bucket = {}
            self._fav_allowed_uploads[eid] = bucket
        bucket[str(source_id)] = dict(meta)
        if len(bucket) > 256:
            for k in list(bucket.keys())[: len(bucket) - 256]:
                bucket.pop(k, None)
        self._fav_allowed_uploads.move_to_end(eid)
        while len(self._fav_allowed_uploads) > 256:
            self._fav_allowed_uploads.popitem(last=False)

    def _get_cached_fav_media(self, key: tuple[int, str, str]) -> tuple[bytes, str, str] | None:
        hit = self._fav_media_cache.get(key)
        if hit is None:
            return None
        raw, mime, fname, ts = hit
        if time.monotonic() - ts > _FAV_MEDIA_CACHE_TTL:
            self._fav_media_cache.pop(key, None)
            self._fav_media_cache_bytes = max(0, self._fav_media_cache_bytes - len(raw))
            return None
        self._fav_media_cache.move_to_end(key)
        return raw, mime, fname

    def _put_cached_fav_media(self, key: tuple[int, str, str], raw: bytes, mime: str, fname: str) -> None:
        if not raw or len(raw) > _FAV_MEDIA_CACHE_ITEM_MAX_BYTES:
            return
        old = self._fav_media_cache.pop(key, None)
        if old is not None:
            self._fav_media_cache_bytes = max(0, self._fav_media_cache_bytes - len(old[0]))
        self._fav_media_cache[key] = (raw, mime, fname, time.monotonic())
        self._fav_media_cache_bytes += len(raw)
        while (
            len(self._fav_media_cache) > _FAV_MEDIA_CACHE_MAX_ITEMS
            or self._fav_media_cache_bytes > _FAV_MEDIA_CACHE_MAX_BYTES
        ):
            _, evicted = self._fav_media_cache.popitem(last=False)
            self._fav_media_cache_bytes = max(0, self._fav_media_cache_bytes - len(evicted[0]))

    def _evict_fav_caches(self, fid: int) -> None:
        fid_int = int(fid)
        self._fav_avail_types_cache = None
        self._fav_note_full_text.pop(fid_int, None)
        for cache in (self._fav_note_summary_cache, self._fav_preview_cache, self._fav_note_html_cache):
            for k in [k for k in cache if k[0] == fid_int]:
                cache.pop(k, None)
        for k in [k for k in self._fav_media_cache if k[0] == fid_int]:
            old = self._fav_media_cache.pop(k, None)
            if old is not None:
                self._fav_media_cache_bytes = max(0, self._fav_media_cache_bytes - len(old[0]))

    async def _hydrate_fav_list_previews(self, raw_items: list[dict]) -> dict[int, dict[str, Any]]:
        """Hydrate preview metadata (first media `dataId` or `channels` cover) for v4.5.0 list cards."""
        previews: dict[int, dict[str, Any]] = {}
        to_fetch: list[tuple[int, int, str]] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            ftype = str(it.get("type") or "")
            if ftype not in ("image", "video", "sight", "channels"):
                continue
            if str(it.get("status") or "complete") == "pending":
                continue
            try:
                fid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if fid <= 0:
                continue
            if ftype == "channels" and isinstance(it.get("channels"), dict):
                previews[fid] = {"channels": it["channels"]}
                continue
            if ftype in ("image", "video", "sight") and isinstance(it.get("dataItems"), list):
                for d in it["dataItems"]:
                    if isinstance(d, dict) and str(d.get("type") or "") in ("image", "video", "sight"):
                        did = str(d.get("dataId") or "").strip()
                        if did and _FAV_DATA_ID_RE.fullmatch(did):
                            previews[fid] = {
                                "thumbDataId": did,
                                "thumbType": str(d.get("type") or ftype),
                                "title": str(d.get("title") or "").strip(),
                                "format": str(d.get("format") or "").strip(),
                            }
                            break
                if fid in previews:
                    continue
            try:
                upd = int(it.get("updatedAt") or it.get("createdAt") or 0)
            except (TypeError, ValueError):
                upd = 0
            cached = self._fav_preview_cache.get((fid, upd))
            if cached is not None:
                self._fav_preview_cache.move_to_end((fid, upd))
                previews[fid] = cached
            elif len(to_fetch) < _FAV_PREVIEW_HYDRATE_MAX:
                to_fetch.append((fid, upd, ftype))

        if not to_fetch:
            return previews

        sem = asyncio.Semaphore(6)

        async def _fetch_one(fid: int, upd: int, ftype: str) -> None:
            async with sem:
                try:
                    detail = await self.bridge.wx.favorite(fid)
                except WeChatError:
                    return
                if not isinstance(detail, dict):
                    return
                info: dict[str, Any] = {}
                if ftype == "channels" and isinstance(detail.get("channels"), dict):
                    info["channels"] = detail["channels"]
                else:
                    for d in detail.get("dataItems") or []:
                        if not isinstance(d, dict):
                            continue
                        dt = str(d.get("type") or "")
                        did = str(d.get("dataId") or "").strip()
                        if dt in ("image", "video", "sight") and did and _FAV_DATA_ID_RE.fullmatch(did):
                            info = {
                                "thumbDataId": did,
                                "thumbType": dt,
                                "title": str(d.get("title") or "").strip(),
                                "format": str(d.get("format") or "").strip(),
                            }
                            break
                self._fav_preview_cache[(fid, upd)] = info
                self._fav_preview_cache.move_to_end((fid, upd))
                while len(self._fav_preview_cache) > _FAV_PREVIEW_CACHE_MAX:
                    self._fav_preview_cache.popitem(last=False)
                previews[fid] = info

        await asyncio.gather(*(_fetch_one(fid, upd, ftype) for fid, upd, ftype in to_fetch))
        return previews

    async def _load_fav_note_html(
        self, fid: int, upd_ts: int, body_data_id: str, visible_items: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if fid <= 0 or not body_data_id or not _FAV_DATA_ID_RE.fullmatch(body_data_id):
            return None
        key = (int(fid), int(upd_ts))
        cached = self._fav_note_html_cache.get(key)
        if cached is not None:
            self._fav_note_html_cache.move_to_end(key)
            return cached
        try:
            async with self.bridge._media_dl_sem:
                raw_html = await self.bridge.wx.download_favorite_note_html(fid, body_data_id)
        except (WeChatError, Exception) as e:
            log.debug("Favorites note HTML download failed for %s/%s: %s", fid, body_data_id, e)
            return None
        if raw_html is None:
            return None
        parsed = parse_fav_note_html(raw_html, visible_items)
        self._fav_note_html_cache[key] = parsed
        self._fav_note_html_cache.move_to_end(key)
        while len(self._fav_note_html_cache) > _FAV_NOTE_HTML_CACHE_MAX:
            self._fav_note_html_cache.popitem(last=False)
        return parsed

    def _cache_fav_note_summary(self, fid: int, updated_at: int, text: str) -> None:
        if fid <= 0 or not text:
            return
        key = (int(fid), int(updated_at))
        self._fav_note_summary_cache[key] = text
        self._fav_note_summary_cache.move_to_end(key)
        while len(self._fav_note_summary_cache) > _FAV_NOTE_SUMMARY_CACHE_MAX:
            self._fav_note_summary_cache.popitem(last=False)

    def _cache_fav_note_full_text(self, fid: int, text: str) -> None:
        if fid <= 0 or not text:
            return
        key = int(fid)
        self._fav_note_full_text[key] = (fav_note_html_byte_len(text), text)
        self._fav_note_full_text.move_to_end(key)
        while len(self._fav_note_full_text) > _FAV_NOTE_FULL_TEXT_CACHE_MAX:
            self._fav_note_full_text.popitem(last=False)

    def _lookup_fav_note_full_text(
        self, fid: int, *, body_size: int | None, abstract_text: str,
    ) -> str | None:
        entry = self._fav_note_full_text.get(int(fid))
        if entry is None:
            return None
        expected_size, full_text = entry
        if body_size is not None and expected_size != body_size:
            return None
        if abstract_text and fav_note_abstract(full_text) != abstract_text.strip():
            return None
        self._fav_note_full_text.move_to_end(int(fid))
        return full_text

    async def _hydrate_fav_note_summaries(self, raw_items: list[dict]) -> dict[int, str]:
        """Populate preview text for untitled v4.4.0 native notes whose summary omits `dataItems`."""
        summaries: dict[int, str] = {}
        to_fetch: list[tuple[int, int]] = []
        for it in raw_items:
            if not isinstance(it, dict) or it.get("type") != "note":
                continue
            if str(it.get("title") or "").strip() or str(it.get("description") or "").strip():
                continue
            if str(it.get("status") or "complete") == "pending":
                continue
            try:
                fid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if fid <= 0:
                continue
            if "dataItems" in it:
                txt = extract_fav_note_info(it)["note_text"]
                if txt:
                    summaries[fid] = txt
                continue
            try:
                upd = int(it.get("updatedAt") or it.get("createdAt") or 0)
            except (TypeError, ValueError):
                upd = 0
            cached = self._fav_note_summary_cache.get((fid, upd))
            if cached is not None:
                self._fav_note_summary_cache.move_to_end((fid, upd))
                summaries[fid] = cached
            elif len(to_fetch) < _FAV_NOTE_HYDRATE_MAX:
                to_fetch.append((fid, upd))

        if not to_fetch:
            return summaries

        sem = asyncio.Semaphore(6)

        async def _fetch_one(fid: int, upd: int) -> None:
            async with sem:
                try:
                    detail = await self.bridge.wx.favorite(fid)
                except WeChatError:
                    return
                txt = extract_fav_note_info(detail)["note_text"]
                if txt:
                    summaries[fid] = txt
                    self._cache_fav_note_summary(fid, upd, txt)

        await asyncio.gather(*(_fetch_one(fid, upd) for fid, upd in to_fetch))
        return summaries

    async def _resolve_fav_source_cached(
        self,
        source: dict | None,
        *,
        link_titles: dict[str, str] | None = None,
        who_cache: dict[str, str | asyncio.Task[str]] | None = None,
    ) -> str:
        """Resolve a favorite's source label using pre-warmed link titles and singleflight who-cache."""
        if link_titles is None and who_cache is None:
            return await self.bridge._resolve_fav_source(source)
        if not isinstance(source, dict):
            return ""
        from_id = str(source.get("from") or "").strip()
        chat_id = str(source.get("chat") or "").strip()
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        lt = link_titles if link_titles is not None else {}

        async def _who_uncached(uid: str) -> str:
            if not uid:
                return ""
            if self_id and uid == self_id:
                return "我"
            if uid == "filehelper":
                return "文件传输助手"
            if is_group_id(uid):
                if title := lt.get(uid, ""):
                    return title[2:].strip() if title.startswith("👥 ") else title
                try:
                    th = await self.bridge.wx.thread(uid)
                    if dname := str(th.get("displayName") or "").strip():
                        return dname
                except WeChatError:
                    pass
                return uid
            remark, nick = await self.bridge._contact_names(uid)
            return remark or nick or uid

        async def _who(uid: str) -> str:
            if not uid:
                return ""
            if who_cache is None:
                return await _who_uncached(uid)
            hit = who_cache.get(uid)
            if isinstance(hit, str):
                return hit
            if isinstance(hit, asyncio.Task):
                return await asyncio.shield(hit)

            async def _run() -> str:
                try:
                    res = await _who_uncached(uid)
                except Exception:
                    if who_cache.get(uid) is task:
                        who_cache.pop(uid, None)
                    raise
                who_cache[uid] = res
                return res

            task: asyncio.Task[str] = asyncio.create_task(_run())
            who_cache[uid] = task
            return await asyncio.shield(task)

        parts: list[str] = []
        if from_id and chat_id and chat_id != from_id:
            who_from, who_chat = await asyncio.gather(_who(from_id), _who(chat_id))
            if who_from:
                parts.append(who_from)
            if who_chat:
                parts.append(f"群「{who_chat}」")
        elif from_id:
            who_from = await _who(from_id)
            if who_from:
                parts.append(who_from)
        elif chat_id:
            who_chat = await _who(chat_id)
            if who_chat:
                parts.append(f"群「{who_chat}」")
        return " · ".join(parts)

    async def _enrich_fav_items_batch(
        self,
        raw_items: list[dict],
        *,
        note_summaries: dict[int, str],
        previews: dict[int, dict[str, Any]],
        eid: str,
        ticket: str,
    ) -> list[dict]:
        """Enrich a page/search batch concurrently with bounded semaphore & pre-warmed link/name lookups."""
        if not raw_items:
            return []
        try:
            link_titles = {wx: title for wx, title, _ in self.bridge._link_rows() if title}
        except Exception:
            link_titles = {}
        who_cache: dict[str, str | asyncio.Task[str]] = {}
        sem = asyncio.Semaphore(6)

        async def _one(it: dict) -> dict:
            fid = int(it.get("id") or 0)
            async with sem:
                return await self._enrich_fav_item(
                    it,
                    detail=False,
                    note_summary=note_summaries.get(fid, ""),
                    eid=eid,
                    ticket=ticket,
                    preview_meta=previews.get(fid),
                    link_titles=link_titles,
                    who_cache=who_cache,
                )

        return list(await asyncio.gather(*(_one(it) for it in raw_items)))

    async def _enrich_fav_item(
        self,
        item: dict,
        *,
        detail: bool = False,
        note_summary: str = "",
        eid: str = "",
        ticket: str = "",
        preview_meta: dict[str, Any] | None = None,
        link_titles: dict[str, str] | None = None,
        who_cache: dict[str, str | asyncio.Task[str]] | None = None,
    ) -> dict:
        ftype = str(item.get("type") or "other")
        _, type_label = _fav_type_meta(ftype)
        fid = int(item.get("id") or 0)
        raw_title = str(item.get("title") or "").strip()
        raw_desc = str(item.get("description") or "").strip()
        title = replace_wx_emojis(raw_title)
        desc = replace_wx_emojis(raw_desc)
        note_info = extract_fav_note_info(item) if ftype == "note" else None
        raw_note_text = ""
        abstract_truncated = False
        if note_info is not None:
            raw_note_text = note_info["note_text"] or (note_summary.strip() if note_summary else "")
            abstract_truncated = bool(note_info["abstract_truncated"])
            if detail and note_info["has_body_file"]:
                full_cached = self._lookup_fav_note_full_text(
                    fid, body_size=note_info["body_size"], abstract_text=note_info["note_text"],
                )
                if full_cached is not None:
                    raw_note_text = full_cached
                    abstract_truncated = False
        note_text_display = replace_wx_emojis(raw_note_text) if raw_note_text else ""

        preview_title = replace_wx_emojis(_fav_preview_title(item))
        preview_sub = desc if (title and desc and desc != title) else ""
        if ftype == "note" and not raw_title and not raw_desc and raw_note_text:
            note_lines = [ln.strip() for ln in raw_note_text.splitlines() if ln.strip()]
            if note_lines:
                preview_title = replace_wx_emojis(note_lines[0])
                preview_sub = replace_wx_emojis("  ".join(note_lines[1:])) if len(note_lines) > 1 else ""
        elif ftype == "note" and raw_title and not raw_desc and raw_note_text:
            preview_sub = note_text_display

        src_name = await self._resolve_fav_source_cached(
            item.get("source"), link_titles=link_titles, who_cache=who_cache,
        )
        ts = item.get("updatedAt") or item.get("createdAt")
        try:
            upd_ts = int(ts or 0)
        except (TypeError, ValueError):
            upd_ts = 0
        tags = [
            {"id": int(t["id"]), "name": str(t.get("name") or f"#{t['id']}")}
            for t in (item.get("tags") or [])
            if isinstance(t, dict) and t.get("id") is not None
        ]
        file_ext = ""
        if ftype == "file" and "." in raw_title:
            file_ext = raw_title.rsplit(".", 1)[-1].strip()[:6]

        raw_channels = item.get("channels") if isinstance(item.get("channels"), dict) else None
        if raw_channels is None and isinstance(preview_meta, dict) and isinstance(preview_meta.get("channels"), dict):
            raw_channels = preview_meta["channels"]

        thumb_url = ""
        if eid and ticket and fid > 0:
            if ftype == "channels" and raw_channels and raw_channels.get("hasCover"):
                self._note_fav_allowed_channel(eid, fid)
                thumb_url = (
                    f"{self.prefix}/favorites/{quote(eid)}/channels/{fid}/content"
                    f"?variant=thumb&ticket={quote(ticket, safe='')}"
                )
            elif ftype in ("image", "video", "sight") and isinstance(preview_meta, dict):
                tdid = str(preview_meta.get("thumbDataId") or "").strip()
                ttype = str(preview_meta.get("thumbType") or ftype).strip()
                if tdid and _FAV_DATA_ID_RE.fullmatch(tdid):
                    self._note_fav_allowed_item(eid, fid, tdid, {
                        "type": ttype,
                        "title": str(preview_meta.get("title") or raw_title),
                        "format": str(preview_meta.get("format") or ""),
                        "size": None,
                    })
                    thumb_url = (
                        f"{self.prefix}/favorites/{quote(eid)}/item/{fid}/{quote(tdid, safe='')}/media"
                        f"?variant=thumb&ticket={quote(ticket, safe='')}"
                    )

        channels_out: dict[str, Any] | None = None
        if raw_channels is not None:
            has_cover = bool(raw_channels.get("hasCover"))
            playable = bool(raw_channels.get("playable"))
            if eid and fid > 0 and (has_cover or playable):
                self._note_fav_allowed_channel(eid, fid)
            ch_base = f"{self.prefix}/favorites/{quote(eid)}/channels/{fid}/content" if (eid and ticket and fid > 0) else ""
            t_q = quote(ticket, safe="") if ticket else ""
            channels_out = {
                "kind": str(raw_channels.get("kind") or "video"),
                "author": replace_wx_emojis(str(raw_channels.get("author") or "").strip()),
                "description": replace_wx_emojis(str(raw_channels.get("description") or "").strip()),
                "durationSeconds": raw_channels.get("durationSeconds"),
                "hasCover": has_cover,
                "playable": playable,
                "liveStatus": str(raw_channels.get("liveStatus") or "").strip() or None,
                "width": raw_channels.get("width"),
                "height": raw_channels.get("height"),
                "coverUrl": f"{ch_base}?variant=thumb&ticket={t_q}" if (ch_base and has_cover) else "",
                "videoUrl": f"{ch_base}?variant=full&ticket={t_q}" if (ch_base and playable) else "",
                "downloadUrl": f"{ch_base}?variant=full&download=1&ticket={t_q}" if (ch_base and playable) else "",
            }
            if not raw_title and channels_out["description"]:
                preview_title = channels_out["description"]
            if not preview_sub and channels_out["author"]:
                preview_sub = channels_out["author"]

        out: dict = {
            "id": fid,
            "type": ftype,
            "typeLabel": type_label,
            "title": title,
            "description": desc,
            "noteText": note_text_display,
            "previewTitle": preview_title,
            "previewSub": preview_sub,
            "sourceName": src_name,
            "dateText": _format_fav_cn_date(ts),
            "fullDateText": _format_fav_cn_date(item.get("createdAt") or ts, include_time=True),
            "tags": tags,
            "starred": item.get("starred") if isinstance(item.get("starred"), bool) else None,
            "status": str(item.get("status") or "complete"),
            "fileExt": file_ext,
            "thumbUrl": thumb_url,
            "channels": channels_out,
        }
        if not detail:
            return out

        link = item.get("link") if isinstance(item.get("link"), dict) else None
        if link:
            raw_url = str(link.get("url") or "").strip()
            safe_url = raw_url if raw_url.startswith(("http://", "https://")) else ""
            out["link"] = {
                "url": safe_url,
                "readerUrl": self.reader_page_url(safe_url, back=True) if safe_url else "",
                "title": replace_wx_emojis(str(link.get("title") or "").strip()),
                "description": replace_wx_emojis(str(link.get("description") or "").strip()),
            }
        else:
            out["link"] = None

        loc = item.get("location") if isinstance(item.get("location"), dict) else None
        out["location"] = {
            "poiName": str(loc.get("poiName") or "").strip(),
            "label": str(loc.get("label") or "").strip(),
            "latitude": loc.get("latitude"),
            "longitude": loc.get("longitude"),
        } if loc else None

        data_items_src = note_info["visible_data_items"] if note_info is not None else (item.get("dataItems") or [])
        data_items_out: list[dict] = []
        t_q = quote(ticket, safe="") if ticket else ""
        for d in data_items_src:
            if not isinstance(d, dict):
                continue
            dt = str(d.get("type") or "other")
            _, dlabel = _fav_type_meta(dt)
            did = str(d.get("dataId") or "").strip()
            hid = str(d.get("htmlId") or "").strip()
            raw_dtitle = str(d.get("title") or "").strip()
            fmt = str(d.get("format") or "").strip()
            size_val = d.get("size") if isinstance(d.get("size"), int) and not isinstance(d.get("size"), bool) else None
            item_thumb_url = ""
            item_media_url = ""
            item_dl_url = ""
            if eid and ticket and fid > 0 and did and _FAV_DATA_ID_RE.fullmatch(did) and dt in ("image", "video", "sight", "file"):
                self._note_fav_allowed_item(eid, fid, did, {
                    "type": dt,
                    "title": raw_dtitle,
                    "format": fmt,
                    "size": size_val,
                })
                base_m = f"{self.prefix}/favorites/{quote(eid)}/item/{fid}/{quote(did, safe='')}/media"
                if dt in ("image", "video", "sight"):
                    item_thumb_url = f"{base_m}?variant=thumb&ticket={t_q}"
                item_media_url = f"{base_m}?variant=full&ticket={t_q}"
                item_dl_url = f"{base_m}?variant=full&download=1&ticket={t_q}"
            data_items_out.append({
                "type": dt,
                "typeLabel": dlabel,
                "dataId": did,
                "htmlId": hid,
                "title": replace_wx_emojis(raw_dtitle),
                "description": replace_wx_emojis(str(d.get("description") or "").strip()),
                "format": fmt,
                "size": size_val,
                "sizeText": _fmt_fav_bytes(size_val) if size_val is not None else "",
                "thumbUrl": item_thumb_url,
                "mediaUrl": item_media_url,
                "downloadUrl": item_dl_url,
            })
        out["dataItems"] = data_items_out

        # v4.5.0: hydrate full WeNoteHtmlFile body for sanitized rich rendering + lossless text recovery
        note_html_tree: dict[str, Any] | None = None
        extra_links: list[str] = []
        if ftype == "note" and note_info is not None and note_info["body_data_id"]:
            parsed_html = await self._load_fav_note_html(
                fid, upd_ts, note_info["body_data_id"], data_items_out,
            )
            if parsed_html is not None:
                note_html_tree = {
                    "nodes": _apply_emojis_to_note_nodes(parsed_html["nodes"]),
                    "trailingDataIds": list(parsed_html["trailingDataIds"]),
                    "hasVisibleContent": bool(parsed_html["hasVisibleContent"]),
                }
                extra_links.extend(parsed_html.get("links") or [])
                if parsed_html.get("plainText") or not raw_note_text:
                    raw_note_text = str(parsed_html.get("plainText") or "")
                    note_text_display = replace_wx_emojis(raw_note_text) if raw_note_text else ""
                    out["noteText"] = note_text_display
                    abstract_truncated = False
        out["noteHtmlTree"] = note_html_tree

        md_urls = [*extract_markdown_urls(title), *extract_markdown_urls(desc), *extra_links]
        if note_text_display:
            md_urls.extend(extract_markdown_urls(note_text_display))
        out["readerLinks"] = self.reader_links_for_urls(md_urls, back=True) if md_urls else {}

        ch_out: list[dict] = []
        for m in item.get("chatHistory") or []:
            if not isinstance(m, dict):
                continue
            mt = str(m.get("type") or "other")
            _, mlabel = _fav_type_meta(mt)
            ch_out.append({
                "type": mt,
                "typeLabel": mlabel,
                "senderName": str(m.get("senderName") or "").strip(),
                "timeText": str(m.get("time") or "").strip() or _format_fav_cn_date(m.get("sentAt"), include_time=True),
                "description": replace_wx_emojis(str(m.get("description") or "").strip()),
            })
        out["chatHistory"] = ch_out

        can_edit_note = bool(note_info is not None and note_info["is_rich_editable"])
        out["canEditNote"] = can_edit_note
        out["canEditRichNote"] = can_edit_note
        out["noteAbstractTruncated"] = bool(abstract_truncated)
        out["editableNoteText"] = raw_note_text if can_edit_note else ""
        out["editableAttachments"] = [
            {
                "dataId": d["dataId"],
                "type": d["type"],
                "typeLabel": d["typeLabel"],
                "title": d["title"],
                "format": d["format"],
                "sizeText": d["sizeText"],
                "thumbUrl": d["thumbUrl"],
                "mediaUrl": d["mediaUrl"],
            }
            for d in data_items_out
            if d["type"] in ("image", "video", "file") and d["dataId"]
        ] if can_edit_note else []
        return out

    async def _favorites_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request, max_bytes=_FAV_JSON_MAX_BYTES)
        if err_resp is not None:
            return err_resp
        init_data = str(payload.get("initData") or "")
        ticket_in = str(payload.get("ticket") or "")
        sig_in = str(payload.get("sig") or "")
        err = self._authorize_favorites(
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

        ticket = self._stable_favorites_ticket(eid, str(payload.get("ticket") or ""))
        action = str(payload.get("action") or "list").strip()

        async def _safe_tags() -> list[dict]:
            try:
                return await self.bridge.wx.favorite_tags()
            except WeChatError:
                return []

        try:
            if action == "tags":
                tags = await self.bridge.wx.favorite_tags()
                return web.json_response({"ticket": ticket, "tags": tags}, headers={"Cache-Control": "no-store"})

            if action == "detail":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                enriched = await self._enrich_fav_item(
                    fav,
                    detail=True,
                    eid=eid,
                    ticket=ticket,
                )
                enriched["canShareToMoments"] = bool(enriched.get("link") and enriched["link"].get("url"))
                return web.json_response(
                    {
                        "ticket": ticket,
                        "item": enriched,
                        "tags": tags,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "share_to_moments":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                fav = await self.bridge.wx.favorite(fid)
                link = fav.get("link") if isinstance(fav.get("link"), dict) else None
                raw_url = str(link.get("url") or "").strip() if link else ""
                if not raw_url.startswith(("http://", "https://")):
                    return web.json_response(
                        {"error": "该收藏条目不包含可分享的网页链接"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                title = str((link.get("title") if link else "") or fav.get("title") or "").strip()
                did = self.create_moments_share_draft(
                    url=raw_url,
                    title=title,
                    auto_resolve=True,
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "draftId": did,
                        "pageUrl": self.moments_share_page_url(
                            did,
                            back=True,
                            signed=should_sign_inapp_nav(init_data, sig_in, self.bridge.cfg.telegram.bot_token),
                        ),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "search":
                kw = str(payload.get("query") or "").strip().lower()
                page = await self.bridge.wx.favorites(limit=200)
                raw_items = page.get("items") or []
                note_summaries, previews = await asyncio.gather(
                    self._hydrate_fav_note_summaries(raw_items),
                    self._hydrate_fav_list_previews(raw_items),
                )
                enriched_all = await self._enrich_fav_items_batch(
                    raw_items,
                    note_summaries=note_summaries,
                    previews=previews,
                    eid=eid,
                    ticket=ticket,
                )
                if kw:
                    hits = []
                    for it in enriched_all:
                        t_txt = " ".join(t["name"] for t in it.get("tags") or [])
                        hay = " ".join((
                            it["title"], it["description"], it.get("noteText", ""),
                            it["sourceName"], it["typeLabel"], t_txt, str(it["id"]),
                        )).lower()
                        if kw in hay:
                            hits.append(it)
                else:
                    hits = enriched_all
                return web.json_response(
                    {
                        "ticket": ticket,
                        "items": hits[:80],
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "add_note":
                raw_blocks = payload.get("blocks")
                used_uploads: list[str] = []
                if raw_blocks is not None:
                    clean_blocks, combined_text, b_err = validate_fav_note_blocks(raw_blocks, allow_existing=False)
                    if b_err:
                        return web.json_response({"error": b_err}, status=400, headers={"Cache-Control": "no-store"})
                    allowed_up = self._fav_allowed_uploads.get(eid) or {}
                    for blk in clean_blocks:
                        if blk["kind"] in ("image", "video", "file"):
                            sid = blk["sourceId"]
                            if sid not in allowed_up:
                                return web.json_response(
                                    {"error": "附件上传凭证无效或已过期，请重新上传"},
                                    status=403,
                                    headers={"Cache-Control": "no-store"},
                                )
                            used_uploads.append(sid)
                    res = await self.bridge.wx.add_favorite(note_blocks=clean_blocks)
                    note_text = combined_text
                    is_rich = any(blk["kind"] != "text" for blk in clean_blocks)
                else:
                    note_text, v_err = validate_fav_note_text(str(payload.get("text") or ""))
                    if v_err:
                        return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                    res = await self.bridge.wx.add_favorite(note_text=note_text)
                    is_rich = False
                ok, desc_msg = _describe_fav_add(res, "新建收藏笔记")
                if not ok:
                    plain_err = re.sub(r"<[^>]+>", "", desc_msg)
                    return web.json_response({"error": plain_err}, status=400, headers={"Cache-Control": "no-store"})
                if used_uploads and eid in self._fav_allowed_uploads:
                    for sid in used_uploads:
                        self._fav_allowed_uploads[eid].pop(sid, None)
                self._fav_avail_types_cache = None
                fav_raw = res.get("favorite") if isinstance(res.get("favorite"), dict) else None
                fid_val = res.get("id")
                outcome = str(res.get("outcome") or "applied")
                if outcome == "applied" and fid_val is not None:
                    new_fid = int(fid_val)
                    if not is_rich and note_text:
                        self._cache_fav_note_full_text(new_fid, note_text)
                    if fav_raw is not None and note_text:
                        try:
                            upd = int(fav_raw.get("updatedAt") or fav_raw.get("createdAt") or 0)
                        except (TypeError, ValueError):
                            upd = 0
                        self._cache_fav_note_summary(new_fid, upd, note_text)
                enriched = (
                    await self._enrich_fav_item(
                        fav_raw,
                        detail=False,
                        note_summary=note_text,
                        eid=eid,
                        ticket=ticket,
                    )
                    if fav_raw else None
                )
                plain = "已保存微信笔记" if outcome == "applied" else "笔记已提交，下次同步后显示"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "outcome": outcome,
                        "id": fid_val,
                        "item": enriched,
                        "message": plain,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "edit_note":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                if fid <= 0:
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                raw_blocks = payload.get("blocks")
                used_uploads = []
                if raw_blocks is not None:
                    clean_blocks, combined_text, b_err = validate_fav_note_blocks(raw_blocks, allow_existing=True)
                    if b_err:
                        return web.json_response({"error": b_err}, status=400, headers={"Cache-Control": "no-store"})
                    allowed_up = self._fav_allowed_uploads.get(eid) or {}
                    for blk in clean_blocks:
                        if blk["kind"] in ("image", "video", "file"):
                            sid = blk["sourceId"]
                            if sid not in allowed_up:
                                return web.json_response(
                                    {"error": "附件上传凭证无效或已过期，请重新上传"},
                                    status=403,
                                    headers={"Cache-Control": "no-store"},
                                )
                            used_uploads.append(sid)
                    res = await self.bridge.wx.edit_favorite_note(fid, blocks=clean_blocks)
                    note_text = combined_text
                    is_rich = any(blk["kind"] != "text" for blk in clean_blocks)
                else:
                    note_text, v_err = validate_fav_note_text(str(payload.get("text") or ""))
                    if v_err:
                        return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                    res = await self.bridge.wx.edit_favorite_note(fid, note_text)
                    is_rich = False
                outcome = str(res.get("outcome") or "").strip()
                if outcome in ("applied", "conflict_copy", "unconfirmed") and used_uploads and eid in self._fav_allowed_uploads:
                    for sid in used_uploads:
                        self._fav_allowed_uploads[eid].pop(sid, None)
                if outcome == "applied":
                    self._evict_fav_caches(fid)
                    if not is_rich and note_text:
                        self._cache_fav_note_full_text(fid, note_text)
                    enriched = None
                    try:
                        fav = await self.bridge.wx.favorite(fid)
                    except WeChatError:
                        fav = None
                    if isinstance(fav, dict) and fav:
                        try:
                            upd = int(fav.get("updatedAt") or fav.get("createdAt") or 0)
                        except (TypeError, ValueError):
                            upd = 0
                        if note_text:
                            self._cache_fav_note_summary(fid, upd, note_text)
                        enriched = await self._enrich_fav_item(
                            fav,
                            detail=True,
                            eid=eid,
                            ticket=ticket,
                        )
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "applied",
                            "id": fid,
                            "item": enriched,
                            "message": "已保存笔记修改",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                if outcome == "conflict_copy":
                    self._evict_fav_caches(fid)
                    copy_id = res.get("conflictCopyId")
                    if copy_id is not None and not is_rich and note_text:
                        try:
                            self._cache_fav_note_full_text(int(copy_id), note_text)
                        except (TypeError, ValueError):
                            pass
                    enriched = None
                    try:
                        fav = await self.bridge.wx.favorite(fid)
                    except WeChatError:
                        fav = None
                    if isinstance(fav, dict) and fav:
                        enriched = await self._enrich_fav_item(
                            fav,
                            detail=True,
                            eid=eid,
                            ticket=ticket,
                        )
                    msg = (
                        f"原笔记已在其他设备修改，你的修改已另存为冲突副本（#{copy_id}）"
                        if copy_id is not None
                        else "原笔记已在其他设备修改，你的修改已另存为冲突副本"
                    )
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "conflict_copy",
                            "id": fid,
                            "conflictCopyId": copy_id,
                            "item": enriched,
                            "message": msg,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                if outcome == "unconfirmed":
                    self._evict_fav_caches(fid)
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "unconfirmed",
                            "id": fid,
                            "item": None,
                            "message": "笔记修改已提交给微信，下次同步后显示最新内容",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                code = res.get("serviceCode")
                suffix = f"（错误码 {code}）" if code is not None else ""
                return web.json_response(
                    {"error": f"微信拒绝了修改收藏笔记{suffix}"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )

            if action == "add_text":
                text = str(payload.get("text") or "").strip()
                if not text:
                    return web.json_response(
                        {"error": "收藏内容不能为空"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                if len(text.encode("utf-8")) > FAV_TEXT_MAX_BYTES:
                    return web.json_response(
                        {"error": "收藏文本超过大小限制（最大 512 KiB）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                res = await self.bridge.wx.add_favorite(text=text)
                ok, desc_msg = _describe_fav_add(res, "新建文字收藏")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                self._fav_avail_types_cache = None
                fav_raw = res.get("favorite") if isinstance(res.get("favorite"), dict) else None
                enriched = await self._enrich_fav_item(fav_raw, detail=False) if fav_raw else None
                plain = "已添加到微信收藏" if res.get("outcome") == "applied" else "已提交收藏，下次同步后显示"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "outcome": str(res.get("outcome") or "applied"),
                        "id": res.get("id"),
                        "item": enriched,
                        "message": plain,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_starred":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                starred_flag = payload.get("starred")
                if fid <= 0 or not isinstance(starred_flag, bool):
                    return web.json_response({"error": "星标状态参数无效"}, status=400, headers={"Cache-Control": "no-store"})
                try:
                    res = await self.bridge.wx.set_favorite_starred(fid, starred_flag)
                except WeChatError as e:
                    if e.status == 400 and e.code in ("invalid_request", "invalid_favorite_tag"):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本不支持收藏标星，请升级至 v4.15.0 及以上"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                new_starred = res["starred"] if isinstance(res.get("starred"), bool) else starred_flag
                self._fav_avail_types_cache = None
                try:
                    fav = dict(await self.bridge.wx.favorite(fid))
                except WeChatError:
                    fav = {"id": fid}
                # Reflect accepted star state immediately (profile sync may follow asynchronously).
                fav["starred"] = new_starred
                enriched = await self._enrich_fav_item(
                    fav,
                    detail=True,
                    eid=eid,
                    ticket=ticket,
                )
                enriched["canShareToMoments"] = bool(enriched.get("link") and enriched["link"].get("url"))
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "starred": new_starred,
                        "item": enriched,
                        "message": "已标星收藏" if new_starred else "已取消星标",
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "edit_tags":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                add_raw = payload.get("addTags") or []
                rem_raw = payload.get("removeTags") or []
                add_tags: list[int | str] = []
                for x in add_raw:
                    if isinstance(x, int) and not isinstance(x, bool):
                        add_tags.append(x)
                    elif isinstance(x, str):
                        name, v_err = validate_fav_tag_name(x)
                        if v_err:
                            return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                        add_tags.append(name)
                remove_tags: list[int | str] = [
                    x for x in rem_raw if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip())
                ]
                res = await self.bridge.wx.update_favorite_tags(
                    fid, add_tags=add_tags or None, remove_tags=remove_tags or None,
                )
                edits = res.get("tags") or []
                unconfirmed = any(isinstance(e, dict) and e.get("outcome") == "unconfirmed" for e in edits)
                msg = "标签修改已提交，下次同步后更新" if unconfirmed else "已保存收藏标签"
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                enriched = await self._enrich_fav_item(
                    fav,
                    detail=True,
                    eid=eid,
                    ticket=ticket,
                )
                enriched["canShareToMoments"] = bool(enriched.get("link") and enriched["link"].get("url"))
                return web.json_response(
                    {"ticket": ticket, "ok": True, "item": enriched, "tags": tags, "message": msg},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_fav":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite(fid)
                ok, desc_msg = _describe_fav_change(res, "删除收藏")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                self._evict_fav_caches(fid)
                tags = await _safe_tags()
                plain = "已删除收藏" if res.get("outcome") == "applied" else "已提交删除，下次同步后生效"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": plain, "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "batch_edit_tags":
                raw_ids = payload.get("favIds")
                if not isinstance(raw_ids, list):
                    return web.json_response({"error": "请选择至少一条收藏"}, status=400, headers={"Cache-Control": "no-store"})
                fav_ids: list[int] = []
                for x in raw_ids:
                    if isinstance(x, bool):
                        continue
                    try:
                        fid = int(x)
                    except (TypeError, ValueError):
                        continue
                    if fid > 0 and fid not in fav_ids:
                        fav_ids.append(fid)
                    if len(fav_ids) >= 50:
                        break
                if not fav_ids:
                    return web.json_response({"error": "请选择至少一条有效收藏"}, status=400, headers={"Cache-Control": "no-store"})
                add_raw = payload.get("addTags") or []
                rem_raw = payload.get("removeTags") or []
                add_tags: list[int | str] = []
                for x in add_raw:
                    if isinstance(x, int) and not isinstance(x, bool):
                        add_tags.append(x)
                    elif isinstance(x, str):
                        name, v_err = validate_fav_tag_name(x)
                        if v_err:
                            return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                        add_tags.append(name)
                remove_tags: list[int | str] = [
                    x for x in rem_raw if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip())
                ]
                if not add_tags and not remove_tags:
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "updatedIds": [],
                            "failedCount": 0,
                            "tags": await _safe_tags(),
                            "message": "标签没有变化",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                sem = asyncio.Semaphore(4)

                async def _tag_one(fid: int) -> tuple[int, str | None]:
                    async with sem:
                        try:
                            await self.bridge.wx.update_favorite_tags(
                                fid, add_tags=add_tags or None, remove_tags=remove_tags or None,
                            )
                            return fid, None
                        except WeChatError as e:
                            return fid, _fav_api_error(e)

                tag_results = await asyncio.gather(*(_tag_one(fid) for fid in fav_ids))
                updated_ids: list[int] = []
                failed_count = 0
                last_err = "批量更新标签失败"
                for fid, err_s in tag_results:
                    if err_s is None:
                        updated_ids.append(fid)
                    else:
                        failed_count += 1
                        last_err = err_s
                if not updated_ids and failed_count:
                    return web.json_response({"error": last_err}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                msg = (
                    f"已更新 {len(updated_ids)} 条收藏标签"
                    + (f"（{failed_count} 条失败）" if failed_count else "")
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "updatedIds": updated_ids,
                        "failedCount": failed_count,
                        "tags": tags,
                        "message": msg,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "batch_delete_fav":
                raw_ids = payload.get("favIds")
                if not isinstance(raw_ids, list):
                    return web.json_response({"error": "请选择至少一条收藏"}, status=400, headers={"Cache-Control": "no-store"})
                fav_ids: list[int] = []
                for x in raw_ids:
                    if isinstance(x, bool):
                        continue
                    try:
                        fid = int(x)
                    except (TypeError, ValueError):
                        continue
                    if fid > 0 and fid not in fav_ids:
                        fav_ids.append(fid)
                    if len(fav_ids) >= 50:
                        break
                if not fav_ids:
                    return web.json_response({"error": "请选择至少一条有效收藏"}, status=400, headers={"Cache-Control": "no-store"})
                sem = asyncio.Semaphore(4)

                async def _del_one(fid: int) -> tuple[int, str | None]:
                    async with sem:
                        try:
                            res = await self.bridge.wx.delete_favorite(fid)
                            ok, desc_msg = _describe_fav_change(res, "删除收藏")
                            if ok:
                                self._evict_fav_caches(fid)
                                return fid, None
                            return fid, desc_msg
                        except WeChatError as e:
                            return fid, _fav_api_error(e)

                del_results = await asyncio.gather(*(_del_one(fid) for fid in fav_ids))
                deleted_ids: list[int] = []
                failed_count = 0
                last_err = "批量删除收藏失败"
                for fid, err_s in del_results:
                    if err_s is None:
                        deleted_ids.append(fid)
                    else:
                        failed_count += 1
                        last_err = err_s
                if not deleted_ids and failed_count:
                    return web.json_response({"error": last_err}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                msg = (
                    f"已删除 {len(deleted_ids)} 条收藏"
                    + (f"（{failed_count} 条失败）" if failed_count else "")
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "deletedIds": deleted_ids,
                        "failedCount": failed_count,
                        "tags": tags,
                        "message": msg,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "rename_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                new_name, v_err = validate_fav_tag_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.rename_favorite_tag(tid, new_name)
                ok, desc_msg = _describe_fav_change(res, "重命名标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": f"已重命名为「{new_name}」", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite_tag(tid)
                ok, desc_msg = _describe_fav_change(res, "删除标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除收藏标签", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "list"
            cursor = str(payload.get("cursor") or "").strip() or None
            tag_val = payload.get("tag")
            tag_int = int(tag_val) if isinstance(tag_val, int) and not isinstance(tag_val, bool) else None
            ftype = str(payload.get("type") or "").strip()
            try:
                limit = max(1, min(100, int(payload.get("limit") or 20)))
            except (TypeError, ValueError):
                limit = 20

            if ftype == "media":
                page = await self.bridge.wx.favorites(limit=100, cursor=cursor, tag=tag_int)
                raw_items = [it for it in (page.get("items") or []) if it.get("type") in ("image", "video", "sight")]
            elif ftype == "starred":
                page = await self.bridge.wx.favorites(limit=200, cursor=cursor, tag=tag_int)
                raw_items = [it for it in (page.get("items") or []) if it.get("starred") is True]
            else:
                page = await self.bridge.wx.favorites(
                    limit=limit, cursor=cursor, tag=tag_int, fav_type=ftype or None,
                )
                raw_items = page.get("items") or []

            owner_ident = self._directory_identity()
            cached_avail: list[str] | None = None
            need_scan = False
            if cursor is None:
                if page.get("nextCursor") or ftype or tag_int is not None:
                    hit = self._fav_avail_types_cache
                    if hit is not None and hit[0] == owner_ident and (time.monotonic() - hit[2]) < _FAV_AVAIL_TYPES_TTL:
                        cached_avail = list(hit[1])
                    else:
                        need_scan = True

            async def _fetch_avail_scan() -> list[dict] | None:
                try:
                    scan_page = await self.bridge.wx.favorites(limit=200)
                    return scan_page.get("items") or None
                except WeChatError:
                    return None

            async def _noop_tags() -> list[dict] | None:
                return None

            async def _noop_scan() -> list[dict] | None:
                return None

            note_summaries, previews, tags, scanned_items = await asyncio.gather(
                self._hydrate_fav_note_summaries(raw_items),
                self._hydrate_fav_list_previews(raw_items),
                _safe_tags() if cursor is None else _noop_tags(),
                _fetch_avail_scan() if need_scan else _noop_scan(),
            )
            items = await self._enrich_fav_items_batch(
                raw_items,
                note_summaries=note_summaries,
                previews=previews,
                eid=eid,
                ticket=ticket,
            )
            usage_raw = page.get("usage")
            usage = None
            if isinstance(usage_raw, dict) and usage_raw.get("totalBytes"):
                used_s = _fmt_fav_bytes(int(usage_raw.get("usedBytes") or 0))
                tot_s = _fmt_fav_bytes(int(usage_raw.get("totalBytes") or 0))
                usage = {"text": f"{used_s} / {tot_s}"}
            avail_types: list[str] | None = None
            if cursor is None:
                if cached_avail is not None:
                    avail_types = cached_avail
                else:
                    scan_items = scanned_items if scanned_items is not None else raw_items
                    avail_set = {cid for it in scan_items if (cid := _fav_cat_id(it.get("type")))}
                    if any(it.get("starred") is True for it in scan_items):
                        avail_set.add("starred")
                    avail_types = [c for c in _FAV_CAT_ORDER if c in avail_set]
                    if not need_scan or scanned_items is not None:
                        self._fav_avail_types_cache = (owner_ident, list(avail_types), time.monotonic())
            resp_body: dict = {
                "ticket": ticket,
                "items": items,
                "nextCursor": page.get("nextCursor"),
                "usage": usage,
            }
            if tags is not None:
                resp_body["tags"] = tags
            if avail_types is not None:
                resp_body["availableTypes"] = avail_types
            return web.json_response(resp_body, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": _fav_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _favorites_upload(self, request: web.Request) -> web.Response:
        """Stream an image, video, or file from the Favorites note editor into daemon `POST /uploads`."""
        eid = request.match_info["eid"]
        err = self._authorize_favorites(
            eid,
            init_data=str(request.headers.get("X-Favorites-Init-Data") or ""),
            ticket=str(request.headers.get("X-Favorites-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Favorites-Sig") or request.query.get("sig") or ""),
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

        kind = str(request.query.get("kind") or "file").strip().lower()
        if kind not in ("image", "video", "file"):
            return web.json_response(
                {"error": "不支持的笔记附件类型"},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        max_bytes = FAV_NOTE_IMAGE_MAX_BYTES if kind == "image" else FAV_NOTE_FILE_MAX_BYTES
        too_large_msg = FAV_ERRORS["image_size_limit"] if kind == "image" else FAV_ERRORS["favorite_media_too_large"]
        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
            return web.json_response(
                {"error": too_large_msg},
                status=413,
                headers={"Cache-Control": "no-store", "Connection": "close"},
            )

        fallback_name = "photo.jpg" if kind == "image" else ("video.mp4" if kind == "video" else "attachment.bin")
        filename = _safe_fav_filename(request.query.get("filename") or "", fallback_name)
        req_mime = str(request.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()
        if not req_mime:
            req_mime = "application/octet-stream"

        buf = bytearray()
        tmp_path: Path | None = None
        tmp_fp = None
        total = 0

        def _open_spool(initial: bytes) -> tuple[Path, Any]:
            fd, path_s = tempfile.mkstemp(prefix="wx_fav_up_")
            fp = os.fdopen(fd, "wb")
            fp.write(initial)
            return Path(path_s), fp

        async with self._upload_sem:
            try:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        return web.json_response(
                            {"error": too_large_msg},
                            status=413,
                            headers={"Cache-Control": "no-store", "Connection": "close"},
                        )
                    if tmp_fp is None and total > _FAV_UPLOAD_MEM_MAX:
                        tmp_path, tmp_fp = await asyncio.to_thread(_open_spool, bytes(buf))
                        buf.clear()
                    if tmp_fp is not None:
                        await asyncio.to_thread(tmp_fp.write, chunk)
                    else:
                        buf.extend(chunk)
                if tmp_fp is not None:
                    await asyncio.to_thread(tmp_fp.close)
                    tmp_fp = None

                if total == 0:
                    return web.json_response(
                        {"error": "上传的文件为空"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )

                if tmp_path is not None:
                    media = Media(b"", req_mime, filename, path=str(tmp_path))
                else:
                    media = Media(bytes(buf), req_mime, filename)

                up = await self.bridge.wx.upload_media(media)
                src_id = str(up.get("id") or "").strip()
                if not src_id:
                    return web.json_response(
                        {"error": "上传附件失败，未返回文件 ID"},
                        status=502,
                        headers={"Cache-Control": "no-store"},
                    )
                self._note_fav_allowed_upload(eid, src_id, {"kind": kind, "filename": filename, "size": total})
                ticket = self._stable_favorites_ticket(
                    eid, str(request.headers.get("X-Favorites-Ticket") or request.query.get("ticket") or ""),
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "sourceId": src_id,
                        "kind": kind,
                        "filename": filename,
                        "size": total,
                        "sizeText": _fmt_fav_bytes(total),
                    },
                    headers={"Cache-Control": "no-store"},
                )
            except WeChatError as e:
                return web.json_response(
                    {"error": _fav_api_error(e)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            finally:
                if tmp_fp is not None:
                    try:
                        await asyncio.to_thread(tmp_fp.close)
                    except Exception:
                        pass
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass

    async def _proxy_fav_stream(
        self,
        request: web.Request,
        stream_cm,
        *,
        is_image: bool,
        default_mime: str,
        download_name: str,
        as_download: bool,
        cache_key: tuple[int, str, str] | None = None,
        reraise_codes: frozenset[str] = frozenset(),
    ) -> web.StreamResponse:
        """Proxy a daemon media/Channels stream with zero-buffer Range 206 / HEAD streaming & image WXGF transcoding."""
        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        try:
            async with stream_cm as upstream:
                up_status = upstream.status_code
                up_etag = (upstream.headers.get("etag") or "").strip()
                up_cr = (upstream.headers.get("content-range") or "").strip()
                up_cl_raw = (upstream.headers.get("content-length") or "").strip()
                up_cl = int(up_cl_raw) if up_cl_raw.isdigit() else None
                mime = (
                    upstream.headers.get("content-type") or default_mime
                ).split(";")[0].strip().lower() or default_mime

                if up_status == 304:
                    h304 = {
                        "Cache-Control": "private, max-age=1800, immutable",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    }
                    if up_etag:
                        h304["ETag"] = up_etag
                    return web.Response(status=304, headers=h304)

                if up_status == 416:
                    h416 = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
                    if up_cr:
                        h416["Content-Range"] = up_cr
                    if up_etag:
                        h416["ETag"] = up_etag
                    return web.Response(status=416, headers=h416)

                # Small images without Range (GET only): buffer so we can transcode WXGF, sniff MIME, and cache
                if (
                    not is_head
                    and is_image
                    and not range_hdr
                    and up_status == 200
                    and (up_cl is None or up_cl <= _FAV_MEDIA_CACHE_ITEM_MAX_BYTES)
                ):
                    buf = bytearray()
                    too_big = False
                    async for chunk in upstream.aiter_bytes(65536):
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > _FAV_MEDIA_CACHE_ITEM_MAX_BYTES:
                            too_big = True
                            # Fall through to streaming with already-read prefix
                            headers = {
                                "Cache-Control": "private, max-age=600",
                                "X-Content-Type-Options": "nosniff",
                                "Accept-Ranges": "bytes",
                                "Content-Type": mime,
                            }
                            if up_etag:
                                headers["ETag"] = up_etag
                            if as_download:
                                headers["Content-Disposition"] = _content_disposition_attachment(download_name)
                            resp = web.StreamResponse(status=200, headers=headers)
                            if up_cl is not None:
                                resp.content_length = up_cl
                            try:
                                await resp.prepare(request)
                                await resp.write(bytes(buf))
                                await resp.write(chunk)
                                async for rest_chunk in upstream.aiter_bytes(65536):
                                    if rest_chunk:
                                        await resp.write(rest_chunk)
                                await resp.write_eof()
                            except ConnectionError:
                                pass
                            return resp
                        buf.extend(chunk)
                    if not too_big:
                        raw = bytes(buf)
                        if mime == "image/x-wxgf" or raw.startswith(b"wxgf"):
                            ffmpeg = stickers.find_ffmpeg()
                            if not ffmpeg:
                                return web.json_response(
                                    {"error": MEDIA_REASONS["wxgf_decoder_unavailable"], "code": "wxgf_decoder_unavailable"},
                                    status=404,
                                    headers={"Cache-Control": "no-store"},
                                )

                            def _decode_wxgf(data: bytes = raw, ff: str = ffmpeg) -> bytes:
                                im = stickers.wxgf_to_image(data, ff)
                                out_buf = io.BytesIO()
                                stickers.on_white(im).save(out_buf, "JPEG", quality=90)
                                return out_buf.getvalue()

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
                        if cache_key is not None and raw:
                            self._put_cached_fav_media(cache_key, raw, mime, download_name)
                        extra_hdrs = {"Accept-Ranges": "bytes"}
                        if as_download:
                            extra_hdrs["Content-Disposition"] = _content_disposition_attachment(download_name)
                        return cached_binary_response(
                            request,
                            raw,
                            mime,
                            cache_control="private, max-age=600",
                            extra_headers=extra_hdrs,
                            allow_range_skip_304=True,
                        )

                # Zero-buffer streaming pass-through (videos, files, Range 206, large images)
                headers = {
                    "Cache-Control": "private, max-age=600",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                    "Content-Type": mime,
                }
                if up_etag:
                    headers["ETag"] = up_etag
                if up_cr:
                    headers["Content-Range"] = up_cr
                if as_download:
                    headers["Content-Disposition"] = _content_disposition_attachment(download_name)
                resp = web.StreamResponse(status=up_status, headers=headers)
                if up_cl is not None:
                    resp.content_length = up_cl
                try:
                    await resp.prepare(request)
                    if is_head:
                        await resp.write_eof()
                        return resp
                    async for chunk in upstream.aiter_bytes(65536):
                        if chunk:
                            await resp.write(chunk)
                    await resp.write_eof()
                except ConnectionError:
                    pass
                return resp
        except WeChatError as e:
            if e.code in reraise_codes:
                raise
            code = e.code
            friendly = FAV_ERRORS.get(code) or MEDIA_REASONS.get(code) or code
            status = 410 if code == "media_expired" else (e.status if 400 <= e.status < 600 else 502)
            return web.json_response(
                {"error": friendly, "code": code},
                status=status,
                headers={"Cache-Control": "no-store"},
            )

    def _authorize_fav_media(self, eid: str, request: web.Request) -> bool:
        bot_token = self.bridge.cfg.telegram.bot_token
        ticket = request.query.get("ticket", "")
        if ticket and verify_handoff_ticket(ticket, f"f:{eid}", bot_token):
            return True
        sig = request.query.get("sig", "")
        return bool(sig and verify_favorites_sig(sig, eid, bot_token))

    async def _favorites_item_media(self, request: web.Request) -> web.StreamResponse:
        """Serve a v4.5.0 favorite item attachment (image, video, sight, or file) with Range & download support."""
        eid = request.match_info["eid"]
        if not self._authorize_fav_media(eid, request):
            return web.Response(status=403, text="forbidden")
        try:
            fid = int(request.match_info["fid"])
        except (TypeError, ValueError):
            return web.Response(status=400, text="invalid favorite id")
        data_id = str(request.match_info["data_id"] or "").strip()
        if fid <= 0 or not _FAV_DATA_ID_RE.fullmatch(data_id):
            return web.Response(status=400, text="invalid item id")
        allowed = self._fav_allowed_items.get(eid)
        meta = allowed.get((fid, data_id)) if allowed is not None else None
        if meta is None:
            return web.Response(status=403, text="forbidden")

        item_type = str(meta.get("type") or "file").strip().lower()
        variant = "thumb" if request.query.get("variant") == "thumb" else "full"
        as_download = request.query.get("download") in ("1", "true", "yes") or (item_type == "file" and variant == "full")
        want_thumb = variant == "thumb"
        is_image = want_thumb or item_type == "image"
        is_video = not want_thumb and item_type in ("video", "sight")
        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
        inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
        cache_key = (fid, data_id, variant) if is_image else None

        def _fav_asset_error_response(raw_code: object) -> web.Response:
            code = str(raw_code or "下载失败")
            friendly = FAV_ERRORS.get(code) or MEDIA_REASONS.get(code) or code
            if code in ("media_expired", "已过期"):
                status = 410
            elif code in ("文件太大", "favorite_media_too_large", "image_size_limit"):
                status = 413
            elif code in ("favorite_item_not_found", "favorite_not_found", "unsupported_media", "media_asset_not_found"):
                status = 404
            else:
                status = 502
            return web.json_response(
                {"error": friendly, "code": code},
                status=status,
                headers={"Cache-Control": "no-store"},
            )

        def _fav_download_name(asset_obj: dict) -> str:
            fmt = str(meta.get("format") or "").strip().lstrip(".")
            raw_name = str(asset_obj.get("filename") or meta.get("title") or "").strip()
            if raw_name and fmt and "." not in raw_name:
                raw_name = f"{raw_name}.{fmt}"
            fallback_name = (
                f"fav-{fid}-{data_id}.jpg" if is_image
                else (f"fav-{fid}-{data_id}.mp4" if item_type in ("video", "sight") else f"fav-{fid}-{data_id}.{fmt or 'bin'}")
            )
            return _safe_fav_filename(raw_name, fallback_name)

        if cache_key is not None and not range_hdr:
            if cached := self._get_cached_fav_media(cache_key):
                raw_c, mime_c, name_c = cached
                extra_hdrs = {"Accept-Ranges": "bytes"}
                if as_download:
                    extra_hdrs["Content-Disposition"] = _content_disposition_attachment(name_c)
                return cached_binary_response(
                    request, raw_c, mime_c, cache_control="private, max-age=600", extra_headers=extra_hdrs,
                )

        # Stream uncached Favorites videos on demand via /media/{id}/content
        # without waiting for a full transfer job (and serve cached videos straight from disk).
        if is_video:
            try:
                items = await self.bridge.wx.favorite_item_media(fid, data_id)
            except WeChatError as e:
                return _fav_asset_error_response(e.code)
            except Exception as e:
                log.info("Favorites video asset lookup failed (%s/%s): %s", fid, data_id, e)
                items = None
            if items is not None:
                picked = select_streamable_video_asset(
                    items, _FAV_MEDIA_DOWNLOAD_MAX_BYTES, variant_order=("original", "normal"),
                )
                if isinstance(picked, str):
                    return _fav_asset_error_response(picked)
                if isinstance(picked, dict) and picked.get("id"):
                    dl_name = _fav_download_name(picked)
                    picked_ct = (picked.get("contentType") or "").split(";")[0].strip().lower()
                    default_mime = picked_ct if picked_ct.startswith("video/") else "video/mp4"
                    stream_cm = self.bridge.wx.open_media_content_stream(
                        str(picked["id"]),
                        range_header=range_hdr,
                        if_range=if_range_hdr,
                        if_none_match=inm_hdr,
                        download=as_download,
                        filename=dl_name if as_download else None,
                        method="HEAD" if is_head else "GET",
                    )
                    fallback_codes = (
                        frozenset({"media_not_available"})
                        if picked.get("state") != "available"
                        else frozenset()
                    )
                    try:
                        return await self._proxy_fav_stream(
                            request,
                            stream_cm,
                            is_image=False,
                            default_mime=default_mime,
                            download_name=dl_name,
                            as_download=as_download,
                            cache_key=None,
                            reraise_codes=fallback_codes,
                        )
                    except WeChatError as e:
                        if e.code != "media_not_available":
                            raise
                        log.info(
                            "Favorites v4.6.0 on-demand stream returned media_not_available (%s/%s); falling back to transfer",
                            fid, data_id,
                        )

        lock_key = (fid, data_id, variant)
        lock = self._fav_item_locks.setdefault(lock_key, asyncio.Lock())
        asset: dict | str
        try:
            async with lock:
                if cache_key is not None and not range_hdr:
                    if cached := self._get_cached_fav_media(cache_key):
                        raw_c, mime_c, name_c = cached
                        extra_hdrs = {"Accept-Ranges": "bytes"}
                        if as_download:
                            extra_hdrs["Content-Disposition"] = _content_disposition_attachment(name_c)
                        return cached_binary_response(
                            request, raw_c, mime_c, cache_control="private, max-age=600", extra_headers=extra_hdrs,
                        )
                try:
                    async with self.bridge._media_dl_sem:
                        asset = await self.bridge.wx.ensure_favorite_item_asset(
                            fid,
                            data_id,
                            item_type,
                            _FAV_MEDIA_DOWNLOAD_MAX_BYTES,
                            thumbnail=want_thumb,
                        )
                except WeChatError as e:
                    asset = e.code
                except Exception as e:
                    log.info("Favorites item media ensure failed (%s/%s): %s", fid, data_id, e)
                    asset = "下载失败"
        finally:
            if not lock.locked() and self._fav_item_locks.get(lock_key) is lock:
                self._fav_item_locks.pop(lock_key, None)

        if not isinstance(asset, dict) or not asset.get("id"):
            return _fav_asset_error_response(asset)

        asset_mime = (asset.get("contentType") or "").split(";")[0].strip().lower()
        rep: str | None = None
        if asset_mime == "image/x-wxgf" and is_image:
            preview = asset.get("preview")
            preview_ct = (preview.get("contentType") or "").split(";")[0].strip().lower() if isinstance(preview, dict) else ""
            if preview_ct and preview_ct != "image/x-wxgf":
                rep = "preview"
                asset_mime = preview_ct

        default_mime = (
            "image/jpeg" if is_image
            else ("video/mp4" if item_type in ("video", "sight") else (asset_mime or "application/octet-stream"))
        )
        dl_name = _fav_download_name(asset)

        stream_cm = self.bridge.wx.open_media_content_stream(
            str(asset["id"]),
            representation=rep,
            range_header=range_hdr,
            if_range=if_range_hdr,
            if_none_match=inm_hdr,
            download=as_download,
            filename=dl_name if as_download else None,
            method="HEAD" if is_head else "GET",
        )
        return await self._proxy_fav_stream(
            request,
            stream_cm,
            is_image=is_image,
            default_mime=default_mime,
            download_name=dl_name,
            as_download=as_download,
            cache_key=cache_key,
        )

    async def _favorites_channels_media(self, request: web.Request) -> web.StreamResponse:
        """Serve a v4.5.0+ Channels favorite's cover image or Range-streamed video."""
        eid = request.match_info["eid"]
        if not self._authorize_fav_media(eid, request):
            return web.Response(status=403, text="forbidden")
        try:
            fid = int(request.match_info["fid"])
        except (TypeError, ValueError):
            return web.Response(status=400, text="invalid favorite id")
        allowed = self._fav_allowed_channels.get(eid)
        if fid <= 0 or allowed is None or fid not in allowed:
            return web.Response(status=403, text="forbidden")

        variant = "thumb" if request.query.get("variant") == "thumb" else "full"
        as_download = request.query.get("download") in ("1", "true", "yes")
        is_image = variant == "thumb"
        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        cache_key = (fid, "__channels__", variant) if is_image else None

        if cache_key is not None and not range_hdr:
            if cached := self._get_cached_fav_media(cache_key):
                raw_c, mime_c, name_c = cached
                extra_hdrs = {"Accept-Ranges": "bytes"}
                if as_download:
                    extra_hdrs["Content-Disposition"] = _content_disposition_attachment(name_c)
                return cached_binary_response(
                    request, raw_c, mime_c, cache_control="private, max-age=600", extra_headers=extra_hdrs,
                )

        if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
        inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
        dl_name = f"channels-{fid}.jpg" if is_image else f"channels-{fid}.mp4"
        stream_cm = self.bridge.wx.open_favorite_channels_stream(
            fid,
            variant=variant,
            range_header=range_hdr,
            if_range=if_range_hdr,
            if_none_match=inm_hdr,
            download=as_download,
            filename=dl_name if as_download else None,
            method="HEAD" if is_head else "GET",
        )
        return await self._proxy_fav_stream(
            request,
            stream_cm,
            is_image=is_image,
            default_mime="image/jpeg" if is_image else "video/mp4",
            download_name=dl_name,
            as_download=as_download,
            cache_key=cache_key,
        )
