"""Shared web media helpers (Range parsing, MIME sniffing, attachment headers) and avatar proxy cache."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import time
from urllib.parse import quote

from aiohttp import web
import httpx

from ..formatting import _avatar_photo
from ..wechat import WeChatError, is_group_id, is_wecom_group_id

log = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"^\s*bytes=(\d*)-(\d*)\s*$")
_AVATAR_CACHE_MAX = 256
_AVATAR_CACHE_MAX_BYTES = 4 * 1024 * 1024
_AVATAR_CACHE_ITEM_MAX_BYTES = 512 * 1024
_AVATAR_CACHE_TTL = 600.0
_OWN_AVATAR_CACHE_TTL = 3600.0
_AVATAR_NEGATIVE_MAX = 10000
_AVATAR_NEGATIVE_TTL = 600.0
_AVATAR_MAX_CACHE_ONLY_INFLIGHT = 8
_AVATAR_OPENIM_BUDGET = 12.0
_AVATAR_OPENIM_ATTEMPT_WAIT = 5.0
_AVATAR_DEFAULT_WAIT = 10.0
_OPENIM_DISCOVER_MAX_PROBES = 16
_OPENIM_DISCOVER_BATCH_SIZE = 4
_OPENIM_DISCOVER_NEGATIVE_TTL = 300.0
_OPENIM_DISCOVER_NEGATIVE_MAX = 512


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


def _sniff_upload_image_mime(raw: bytes) -> str | None:
    """Return canonical image MIME for supported profile/cover uploads (JPEG/PNG/GIF/WebP), else `None`."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def parse_cover_offset(raw_offset: str) -> tuple[float | None, str]:
    """Validate optional cover vertical offset query parameter (`[-1.0, 1.0]`)."""
    s = (raw_offset or "").strip()
    if not s:
        return None, ""
    try:
        offset = float(s)
    except ValueError:
        offset = math.nan
    if not math.isfinite(offset) or offset < -1.0 or offset > 1.0:
        return None, "封面位置偏移参数无效"
    return offset, ""


async def read_bounded_upload(
    request: web.Request,
    *,
    max_bytes: int,
    too_large_error: str,
    empty_error: str,
) -> tuple[bytes | None, web.Response | None]:
    """Read a bounded binary upload into memory; return `(bytes, None)` or `(None, JSON error response)`."""
    cl_hdr = request.headers.get("Content-Length")
    if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
        return None, web.json_response(
            {"error": too_large_error}, status=413, headers={"Cache-Control": "no-store"},
        )
    buf = bytearray()
    async for chunk in request.content.iter_chunked(256 * 1024):
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            return None, web.json_response(
                {"error": too_large_error}, status=413, headers={"Cache-Control": "no-store"},
            )
        buf.extend(chunk)
    if not buf:
        return None, web.json_response(
            {"error": empty_error}, status=400, headers={"Cache-Control": "no-store"},
        )
    return bytes(buf), None


def cached_binary_response(
    request: web.Request,
    raw: bytes,
    content_type: str,
    *,
    cache_control: str = "private, max-age=300",
    etag: str = "",
    extra_headers: dict[str, str] | None = None,
    allow_range_skip_304: bool = False,
) -> web.Response:
    """Build a binary `web.Response` with strong `ETag` and `If-None-Match` -> `304 Not Modified`."""
    tag = etag or f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
    headers = {
        "Cache-Control": cache_control,
        "ETag": tag,
        "X-Content-Type-Options": "nosniff",
    }
    if extra_headers:
        headers.update(extra_headers)
    inm = (request.headers.get("If-None-Match") or "").strip()
    if inm and not (allow_range_skip_304 and request.headers.get("Range")):
        matched = inm == "*" or any(
            part.strip().removeprefix("W/") == tag
            for part in inm.split(",")
        )
        if matched:
            return web.Response(status=304, headers=headers)
    return web.Response(body=raw, content_type=content_type, headers=headers)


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
    try:
        await resp.prepare(request)
        if request.method == "HEAD":
            await resp.write_eof()
            return resp
        async for chunk in upstream.aiter_bytes(chunk_size):
            if chunk:
                await resp.write(chunk)
        await resp.write_eof()
    except ConnectionError:
        pass
    return resp


class WebAvatarMixin:
    """Cached WeChat avatar fetch/decode helpers mixed into `WebApp`."""

    def _remember_openim_room(self, uid: str, room_id: str) -> None:
        if not uid or not uid.endswith("@openim") or not is_group_id(room_id):
            return
        missing = getattr(self, "_openim_rooms_missing", None)
        if missing is not None:
            missing.pop(uid, None)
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
        """Find group chats (`@im.chatroom` / `@chatroom`) that contain OpenIM member `uid`.

        Runs under its own bounded semaphore (`_openim_discover_sem`) outside `_avatar_slots`,
        probes at most `_OPENIM_DISCOVER_MAX_PROBES` candidates in small parallel batches, and
        caches negative hits so missing WeCom contacts cannot trigger repeated probe storms.
        """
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

        missing = getattr(self, "_openim_rooms_missing", None)
        if missing is not None and time.monotonic() < missing.get(uid, 0.0):
            return []

        sem = getattr(self, "_openim_discover_sem", None)
        if sem is None:
            sem = asyncio.Semaphore(2)
            self._openim_discover_sem = sem

        async with sem:
            if missing is not None and time.monotonic() < missing.get(uid, 0.0):
                return []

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
            if len(cand_im) + len(cand_std) < _OPENIM_DISCOVER_MAX_PROBES:
                try:
                    for grp in await self.bridge.wx.search_groups("", limit=50):
                        if isinstance(grp, dict):
                            add_cand(str(grp.get("id") or grp.get("roomId") or "").strip())
                except Exception:
                    pass

            probe_list = (cand_im + cand_std)[:_OPENIM_DISCOVER_MAX_PROBES]

            async def _probe_room(room: str) -> str | None:
                try:
                    member = await self.bridge.wx.group_member(room, uid)
                except Exception:
                    return None
                if isinstance(member, dict):
                    mid = str(member.get("id") or member.get("username") or "").strip()
                    if not mid or mid == uid:
                        return room
                return None

            for idx in range(0, len(probe_list), _OPENIM_DISCOVER_BATCH_SIZE):
                batch = probe_list[idx:idx + _OPENIM_DISCOVER_BATCH_SIZE]
                hits = await asyncio.gather(*(_probe_room(r) for r in batch))
                for hit in hits:
                    if hit:
                        add_found(hit)
                        if len(found) >= 2:
                            break
                if len(found) >= 2:
                    break

            if not found and missing is not None:
                missing[uid] = time.monotonic() + _OPENIM_DISCOVER_NEGATIVE_TTL
                missing.move_to_end(uid)
                while len(missing) > _OPENIM_DISCOVER_NEGATIVE_MAX:
                    missing.popitem(last=False)
            return found

    def _pop_avatar_cache(self, uid: str) -> bool:
        old = self._avatar_cache.pop(uid, None)
        if old is None:
            return False
        self._avatar_cache_bytes = max(0, getattr(self, "_avatar_cache_bytes", 0) - len(old[0]))
        return True

    def _clear_avatar_cache(self) -> bool:
        had = bool(self._avatar_cache) or bool(getattr(self, "_avatar_cache_bytes", 0))
        self._avatar_cache.clear()
        self._avatar_cache_bytes = 0
        return had

    def _remember_avatar(self, uid: str, result: tuple[bytes, str] | None, ttl: float) -> None:
        expires = time.monotonic() + ttl
        if result is None:
            self._avatar_missing[uid] = expires
            self._avatar_missing.move_to_end(uid)
            while len(self._avatar_missing) > _AVATAR_NEGATIVE_MAX:
                self._avatar_missing.popitem(last=False)
            return
        self._avatar_missing.pop(uid, None)
        self._pop_avatar_cache(uid)
        raw_len = len(result[0])
        if raw_len > _AVATAR_CACHE_ITEM_MAX_BYTES:
            return
        self._avatar_cache[uid] = (*result, expires)
        self._avatar_cache.move_to_end(uid)
        self._avatar_cache_bytes = getattr(self, "_avatar_cache_bytes", 0) + raw_len
        while (
            len(self._avatar_cache) > _AVATAR_CACHE_MAX
            or self._avatar_cache_bytes > _AVATAR_CACHE_MAX_BYTES
        ):
            _, evicted = self._avatar_cache.popitem(last=False)
            self._avatar_cache_bytes = max(0, self._avatar_cache_bytes - len(evicted[0]))

    def _append_avatar_ver(self, url: str, uid: str, *, explicit_ver: str = "") -> str:
        """Append `&v=<token>` to a Mini App avatar URL when a revision or invalidation version exists."""
        ver = (explicit_ver or "").strip()
        if not ver:
            g = getattr(self, "_avatar_global_version", 0)
            u = getattr(self, "_avatar_versions", {}).get(uid, 0)
            if g or u:
                ver = f"{g}-{u}" if (g and u) else str(u or g)
        if not ver:
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}v={quote(ver, safe='')}"

    async def _get_own_avatar(self, *, ver: str = "", force_refresh: bool = False) -> tuple[bytes, str] | None:
        """Fast-lane own avatar fetch via `GET /profile/avatar`, bypassing the friend `_avatar_slots` queue."""
        owner = self._directory_identity()
        ver_s = (ver or "").strip()
        now = time.monotonic()
        cached = self._own_avatar_cache
        if not force_refresh and cached is not None and cached[0] == owner and (not ver_s or cached[1] == ver_s) and now < cached[4]:
            return cached[2], cached[3]

        key = (owner, ver_s)
        task = None if force_refresh else self._own_avatar_inflight.get(key)
        if task is None:
            async def _run() -> tuple[bytes, str] | None:
                if owner != self._directory_identity():
                    return None
                try:
                    got = await self.bridge.wx.own_avatar()
                except (httpx.HTTPError, WeChatError, asyncio.TimeoutError):
                    return None
                if got is None or owner != self._directory_identity():
                    return None
                raw, ctype = got
                if raw.startswith(b"wxgf"):
                    try:
                        raw = await asyncio.to_thread(_avatar_photo, raw, 240)
                        mime = "image/jpeg"
                    except Exception:
                        return None
                else:
                    mime = _sniff_web_image_mime(raw, ctype)
                self._own_avatar_cache = (owner, ver_s, raw, mime, time.monotonic() + _OWN_AVATAR_CACHE_TTL)
                return raw, mime

            task = asyncio.create_task(_run())
            self._own_avatar_inflight[key] = task

            def _cleanup(t: asyncio.Task, k: tuple[str, str] = key) -> None:
                if self._own_avatar_inflight.get(k) is t:
                    self._own_avatar_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def _get_history_avatar(
        self,
        uid: str,
        *,
        cache_only: bool = False,
        force_refresh: bool = False,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        """Return `(image_bytes, content_type)` for `uid`, bounded by concurrency & negative cache."""
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if self_id and uid == self_id:
            return await self._get_own_avatar(force_refresh=force_refresh)
        owner = self._directory_identity()
        if owner != self._avatar_owner:
            self._clear_avatar_cache()
            self._avatar_missing.clear()
            missing_openim = getattr(self, "_openim_rooms_missing", None)
            if missing_openim is not None:
                missing_openim.clear()
            self._avatar_owner = owner
        now = time.monotonic()
        if not force_refresh:
            cached = self._avatar_cache.get(uid)
            if cached is not None:
                if now < cached[2]:
                    self._avatar_cache.move_to_end(uid)
                    return cached[0], cached[1]
                self._pop_avatar_cache(uid)

            if cache_only and now < self._avatar_missing.get(uid, 0.0):
                return None

        eff_cache_only = False if force_refresh else cache_only
        key = (owner, uid, eff_cache_only, force_refresh)
        task = self._avatar_fetches.get(key)
        if task is None:
            if eff_cache_only and len(self._avatar_fetches) >= _AVATAR_MAX_CACHE_ONLY_INFLIGHT:
                return None

            async def _run() -> tuple[bytes, str] | None:
                if owner != self._directory_identity():
                    return None
                try:
                    res = await self._fetch_and_decode_avatar(
                        uid,
                        cache_only=eff_cache_only,
                        force_refresh=force_refresh,
                        room_ids=room_ids,
                        source_msg_ids=source_msg_ids,
                    )
                except (httpx.HTTPError, WeChatError, asyncio.TimeoutError):
                    # Transient failures must neither break the page nor poison the 404 negative cache.
                    return None
                if owner != self._directory_identity():
                    return None
                if res is not None:
                    self._remember_avatar(uid, res, _AVATAR_CACHE_TTL)
                return res

            task = asyncio.create_task(_run())
            self._avatar_fetches[key] = task

            def _cleanup(t: asyncio.Task, k: tuple[str, str, bool, bool] = key) -> None:
                if self._avatar_fetches.get(k) is t:
                    self._avatar_fetches.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def _fetch_and_decode_avatar(
        self,
        uid: str,
        *,
        cache_only: bool = False,
        force_refresh: bool = False,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        last_why = ""
        tried_rooms: set[str] = set()
        budget_deadline = time.monotonic() + _AVATAR_OPENIM_BUDGET

        async def _try_fetch_openim(rid: str | None) -> tuple[bytes | None, str]:
            rem = budget_deadline - time.monotonic()
            if rem <= 0.2:
                return None, "avatar_retry_budget_exhausted"
            wait_s = min(_AVATAR_OPENIM_ATTEMPT_WAIT, rem)
            if rid:
                return await self.bridge.wx.fetch_avatar(
                    uid, wait=wait_s, retry_delays=(0.3, 0.7), room_id=rid, force_refresh=force_refresh,
                )
            return await self.bridge.wx.fetch_avatar(
                uid, wait=wait_s, retry_delays=(0.3, 0.7), force_refresh=force_refresh,
            )

        slot_sem = getattr(self, "_avatar_refresh_slots", self._avatar_slots) if force_refresh else self._avatar_slots
        async with slot_sem:
            if cache_only and not force_refresh:
                owner = self._directory_identity()
                raw = await self.bridge.wx.cached_avatar(uid)
                if raw is None and owner == self._directory_identity():
                    self._remember_avatar(uid, None, _AVATAR_NEGATIVE_TTL)
                    return None
                if not raw:
                    return None
            elif force_refresh:
                raw = None
            else:
                raw = await self.bridge.wx.avatar(uid)

            if (force_refresh or (not cache_only and not raw)) and getattr(self.bridge, "wx_ready", True):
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

                    if candidates:
                        for rid in candidates[:2]:
                            tried_rooms.add(rid)
                            raw, last_why = await _try_fetch_openim(rid)
                            if raw:
                                self._remember_openim_room(uid, rid)
                                break
                        if not raw and time.monotonic() < budget_deadline:
                            raw, last_why = await _try_fetch_openim(None)
                    else:
                        raw, last_why = await _try_fetch_openim(None)
                else:
                    raw, last_why = await self.bridge.wx.fetch_avatar(
                        uid, wait=_AVATAR_DEFAULT_WAIT, retry_delays=(0.4, 0.8, 1.5),
                        force_refresh=force_refresh,
                    )

        # OpenIM room discovery runs OUTSIDE `_avatar_slots` so missing WeCom avatars never starve global avatars.
        if (
            not cache_only
            and not raw
            and uid.endswith("@openim")
            and getattr(self.bridge, "wx_ready", True)
            and time.monotonic() < budget_deadline
        ):
            discovered = await self._discover_openim_rooms(uid, exclude=tried_rooms)
            if discovered and time.monotonic() < budget_deadline:
                async with self._avatar_slots:
                    for rid in discovered[:2]:
                        tried_rooms.add(rid)
                        raw, last_why = await _try_fetch_openim(rid)
                        if raw:
                            self._remember_openim_room(uid, rid)
                            break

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
