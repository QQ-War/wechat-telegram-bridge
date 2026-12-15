"""Shared web media helpers (Range parsing, MIME sniffing, attachment headers) and avatar proxy cache."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from urllib.parse import quote

import httpx
from aiohttp import web

from ..formatting import _avatar_photo
from ..wechat import is_group_id, is_wecom_group_id

log = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"^\s*bytes=(\d*)-(\d*)\s*$")


def _sniff_web_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    fb = (fallback or "").split(";")[0].strip().lower()
    return fb if fb.startswith("image/") and fb != "image/x-wxgf" else "image/jpeg"


def _parse_single_range(header: str | None, total: int) -> tuple[int, int] | None | str:
    """Parse a single HTTP `Range` header -> `(start, end)` inclusive, `None` if absent, or `'invalid'`."""
    if not header:
        return None
    m = _RANGE_RE.match(header)
    if not m or total <= 0:
        return "invalid"
    raw_start, raw_end = m.group(1), m.group(2)
    if not raw_start and not raw_end:
        return "invalid"
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return "invalid"
        return max(0, total - suffix), total - 1
    start = int(raw_start)
    if start >= total:
        return "invalid"
    end = min(total - 1, int(raw_end)) if raw_end else total - 1
    if end < start:
        return "invalid"
    return start, end


def _content_disposition_attachment(filename: str) -> str:
    clean = re.sub(r'[\x00-\x1f\x7f"\\]', "_", os.path.basename((filename or "file.bin").replace("\\", "/"))).strip()
    if not clean:
        clean = "file.bin"
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '";\\' else "_" for ch in clean).strip(" ._")
    if not ascii_name:
        ext = os.path.splitext(clean)[1]
        ascii_ext = "".join(ch for ch in ext if 32 <= ord(ch) < 127 and ch not in '";\\') if len(ext) <= 16 else ""
        ascii_name = "file" + ascii_ext
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


async def _proxy_passthrough_stream(
    request: web.Request,
    upstream,
    *,
    default_mime: str,
    download_name: str = "",
    as_download: bool = False,
    cache_control: str = "private, max-age=300",
    chunk_size: int = 65536,
) -> web.StreamResponse:
    """Zero-buffer proxy for an upstream `GET`/`HEAD` media stream (`304`, `416`, `206`, `200`, `HEAD`)."""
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
            "Cache-Control": f"{cache_control}, immutable" if "immutable" not in cache_control else cache_control,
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

    headers = {
        "Cache-Control": cache_control,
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
    await resp.prepare(request)
    if request.method == "HEAD":
        await resp.write_eof()
        return resp
    try:
        async for chunk in upstream.aiter_bytes(chunk_size):
            if chunk:
                await resp.write(chunk)
        await resp.write_eof()
    except (ConnectionResetError, BrokenPipeError):
        pass
    return resp


class WebAvatarMixin:
    """Cached WeChat avatar fetch/decode and shared media capability checks mixed into `WebApp`."""

    async def _video_stream_v46_supported(self) -> bool:
        """Detect whether the daemon supports v4.6.0 on-demand HTTP Range video streaming on `/media/{id}/content`."""
        now = time.monotonic()
        cached = getattr(self, "_video_stream_v46_supported_cache", None)
        if cached is not None and now - cached[1] < 60.0:
            return cached[0]
        ver = await self.bridge.wx.daemon_version()
        supported = bool(ver is not None and ver >= (4, 6, 0))
        self._video_stream_v46_supported_cache = (supported, now)
        return supported

    def _remember_openim_room(self, uid: str, room_id: str) -> None:
        if not uid or not uid.endswith("@openim") or not is_group_id(room_id):
            return
        cur = [r for r in self._openim_rooms.get(uid, ()) if r != room_id]
        cur.insert(0, room_id)
        self._openim_rooms[uid] = cur[:4]
        self._openim_rooms.move_to_end(uid)
        while len(self._openim_rooms) > 256:
            self._openim_rooms.popitem(last=False)

    def _remember_member_room(self, uid: str, room_id: str) -> None:
        if not uid or not is_group_id(room_id):
            return
        cur = [r for r in self._member_rooms.get(uid, ()) if r != room_id]
        cur.insert(0, room_id)
        self._member_rooms[uid] = cur[:4]
        self._member_rooms.move_to_end(uid)
        while len(self._member_rooms) > 512:
            self._member_rooms.popitem(last=False)

    async def _discover_openim_rooms(self, uid: str, *, exclude: set[str] | None = None) -> list[str]:
        """Find group chats (`@im.chatroom` / `@chatroom`) that contain OpenIM member `uid`."""
        skip = set(exclude or ())
        found: list[str] = []

        def add_found(room: str) -> None:
            if room and is_group_id(room) and room not in skip and room not in found:
                found.append(room)

        for tid, cached_uid in list(getattr(self.bridge, "names", {}).keys()):
            if cached_uid == uid and is_group_id(tid):
                add_found(tid)
        if found:
            return found

        cand_im: list[str] = []
        cand_std: list[str] = []
        seen_cands: set[str] = set(skip)

        def add_cand(room: str) -> None:
            if not room or not is_group_id(room) or room in seen_cands:
                return
            seen_cands.add(room)
            if is_wecom_group_id(room):
                cand_im.append(room)
            else:
                cand_std.append(room)

        try:
            for tid, _, _ in self.bridge._link_rows():
                add_cand(tid)
        except Exception:
            pass
        try:
            for th in await self.bridge.wx.list_threads(limit=100):
                if isinstance(th, dict):
                    add_cand(str(th.get("id") or "").strip())
        except Exception:
            pass
        if len(cand_im) + len(cand_std) < 25:
            try:
                for grp in await self.bridge.wx.search_groups("", limit=50):
                    if isinstance(grp, dict):
                        add_cand(str(grp.get("id") or grp.get("roomId") or "").strip())
            except Exception:
                pass

        for room in (cand_im + cand_std)[:30]:
            try:
                member = await self.bridge.wx.group_member(room, uid)
            except Exception:
                member = None
            if isinstance(member, dict):
                mid = str(member.get("id") or member.get("username") or "").strip()
                if not mid or mid == uid:
                    add_found(room)
                    if len(found) >= 2:
                        break
        return found

    async def _get_history_avatar(
        self,
        uid: str,
        *,
        cache_only: bool = False,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        """Return `(image_bytes, content_type)` for `uid`, optionally restricting reads to the local cache."""
        owner = self._directory_identity()
        if owner != self._avatar_owner:
            self._avatar_cache.clear()
            self._avatar_missing.clear()
            self._avatar_owner = owner
        now = time.monotonic()
        cached = self._avatar_cache.get(uid)
        if cached is not None:
            if now < cached[2]:
                self._avatar_cache.move_to_end(uid)
                return cached[0], cached[1]
            self._avatar_cache.pop(uid, None)

        if cache_only and now < self._avatar_missing.get(uid, 0):
            return None
        key = (owner, uid, cache_only)
        task = self._avatar_fetches.get(key)
        if task is None:
            # Do not leave hundreds of jobs running after an old client scrolls or closes.
            if len(self._avatar_fetches) >= 2 * self.bridge.cfg.bridge.web_app_avatar_concurrency:
                return None

            async def fetch():
                async with self._avatar_slots:
                    try:
                        disk = self._avatar_disk if owner else None
                        if disk:
                            disk_key = disk.key(owner, uid)
                            row = await asyncio.to_thread(disk.get, disk_key)
                            if row and owner == self._directory_identity():
                                raw, mime, expires = row
                                remaining = expires - time.time()
                                if remaining > 0 and (raw or cache_only):
                                    result = (raw, mime) if raw else None
                                    self._remember_avatar(uid, result, remaining)
                                    return result
                        if owner != self._directory_identity():
                            return None
                        result = await self._fetch_and_decode_avatar(
                            uid, cache_only=cache_only, room_ids=room_ids, source_msg_ids=source_msg_ids,
                        )
                        if owner != self._directory_identity():
                            return None
                        if result is not None:
                            ttl = self.bridge.cfg.bridge.web_app_avatar_cache_ttl
                            self._remember_avatar(uid, result, ttl)
                            if disk:
                                await asyncio.to_thread(disk.put, disk_key, *result, ttl)
                        return result
                    except (httpx.HTTPError, asyncio.TimeoutError):
                        # Transient failures should neither break the page nor poison the negative cache.
                        return None

            task = asyncio.create_task(fetch())
            self._avatar_fetches[key] = task
            task.add_done_callback(lambda _t, k=key: self._avatar_fetches.pop(k, None))
        return await asyncio.shield(task)

    def _remember_avatar(self, uid: str, result: tuple[bytes, str] | None, ttl: float) -> None:
        expires = time.monotonic() + ttl
        if result is None:
            self._avatar_missing[uid] = expires
            self._avatar_missing.move_to_end(uid)
            while len(self._avatar_missing) > 10000:
                self._avatar_missing.popitem(last=False)
            return
        self._avatar_missing.pop(uid, None)
        self._avatar_cache[uid] = (*result, expires)
        self._avatar_cache.move_to_end(uid)
        while len(self._avatar_cache) > 512:
            self._avatar_cache.popitem(last=False)

    async def _fetch_and_decode_avatar(
        self,
        uid: str,
        *,
        cache_only: bool = False,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        if cache_only:
            owner = self._directory_identity()
            raw = await self.bridge.wx.cached_avatar(uid)
            if raw is None and owner == self._directory_identity():
                ttl = self.bridge.cfg.bridge.web_app_avatar_negative_ttl
                self._remember_avatar(uid, None, ttl)
                disk = self._avatar_disk
                if disk and owner:
                    await asyncio.to_thread(disk.put, disk.key(owner, uid), None, None, ttl)
            if not raw:
                return None
        else:
            raw = await self.bridge.wx.avatar(uid)
        last_why = ""
        if not raw and getattr(self.bridge, "wx_ready", True):
            if uid.endswith("@openim"):
                candidates: list[str] = []

                def add_room(rid: str) -> None:
                    if rid and is_group_id(rid) and rid not in candidates:
                        candidates.append(rid)

                for rid in room_ids:
                    add_room(rid)
                for rid in self._openim_rooms.get(uid, ()):
                    add_room(rid)
                for tid, cached_uid in list(getattr(self.bridge, "names", {}).keys()):
                    if cached_uid == uid and is_group_id(tid):
                        add_room(tid)
                if not candidates and source_msg_ids:
                    for mid in source_msg_ids[:2]:
                        try:
                            src_msg = await self.bridge.wx.message(mid)
                        except Exception:
                            continue
                        if isinstance(src_msg, dict):
                            add_room(str(src_msg.get("threadId") or "").strip())
                            if candidates:
                                break

                tried_rooms: set[str] = set()
                if candidates:
                    for rid in candidates[:2]:
                        tried_rooms.add(rid)
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5), room_id=rid,
                        )
                        if raw:
                            self._remember_openim_room(uid, rid)
                            break
                    if not raw:
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                        )
                else:
                    raw, last_why = await self.bridge.wx.fetch_avatar(
                        uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                    )

                if not raw:
                    for rid in (await self._discover_openim_rooms(uid, exclude=tried_rooms))[:2]:
                        tried_rooms.add(rid)
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5), room_id=rid,
                        )
                        if raw:
                            self._remember_openim_room(uid, rid)
                            break
            else:
                raw, last_why = await self.bridge.wx.fetch_avatar(
                    uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                )
        if not raw:
            if last_why:
                log.info("History avatar unavailable for %s: %s", uid, last_why)
            return None
        if raw.startswith(b"wxgf"):
            try:
                raw = await asyncio.to_thread(_avatar_photo, raw, 160)
                content_type = "image/jpeg"
            except Exception:
                return None
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            content_type = "image/png"
        elif raw.startswith(b"GIF8"):
            content_type = "image/gif"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            content_type = "image/webp"
        else:
            content_type = "image/jpeg"
        return raw, content_type
