"""Shared fake agent-wechat daemons, Telegram clients, sockets, and helpers for offline tests."""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import httpx
from telethon import errors, functions, types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge

ACC = "acc1"


def _png(w=132, h=132, color=(10, 120, 200)) -> bytes:
    import io
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "PNG")
    return out.getvalue()


def _webp() -> bytes:
    import io
    from PIL import Image
    im = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    im.paste((255, 0, 0, 255), (100, 100, 400, 400))
    out = io.BytesIO()
    im.save(out, "WEBP")
    return out.getvalue()


AVATAR = _png()  # WeChat hands out ~132 px avatars


def _wxgf_sample(ffmpeg: str | None, w: int, h: int, frames: int, fps: int, *, mask: bool = True) -> bytes | None:
    """A wxgf laid out like WeChat's: one partition per frame, alternating gray alpha mask and colour frame,
    with parameter sets only on each stream's first frame. None when ffmpeg lacks libx265."""
    import re
    import subprocess
    if not ffmpeg or b"libx265" not in subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                                      capture_output=True).stdout:
        return None

    def encode(tmp: str, name: str, src: list[str], pix_fmt: str) -> bytes:
        path = Path(tmp, name)
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", *src, "-frames:v", str(frames), "-c:v", "libx265",
                        "-x265-params", "log-level=none:bframes=0", "-r", str(fps), "-pix_fmt", pix_fmt,
                        "-f", "hevc", str(path)], check=True)
        return path.read_bytes()

    def access_units(stream: bytes) -> list[bytes]:
        starts = [m.start() for m in re.finditer(rb"\x00\x00\x00\x01|(?<!\x00)\x00\x00\x01", stream)]
        units, cur, has_slice = [], b"", False
        for i, s in enumerate(starts):
            nal = stream[s:starts[i + 1] if i + 1 < len(starts) else len(stream)]
            hdr = nal[nal.index(b"\x00\x00\x01") + 3:]
            kind = (hdr[0] >> 1) & 0x3F
            if has_slice and (kind > 31 or hdr[2] & 0x80):
                units.append(cur)
                cur, has_slice = b"", False
            cur += nal
            has_slice |= kind <= 31
        return units + [cur]

    with tempfile.TemporaryDirectory() as tmp:
        lavfi = ["-f", "lavfi", "-i"]
        colour = access_units(encode(tmp, "c.hevc", [*lavfi, f"testsrc2=s={w}x{h}:r={fps}"], "yuv420p"))
        alpha = access_units(encode(tmp, "m.hevc", [*lavfi, f"color=c=black:s={w}x{h}:r={fps}", "-vf",
                                                    f"geq=lum='if(lt(hypot(X-{w / 2},Y-{h / 2}),{min(w, h) / 3}),255,0)'"],
                                    "gray"))
    assert len(colour) == len(alpha) == frames, (len(colour), len(alpha))
    body = b"".join((len(m).to_bytes(4, "big") + m if mask else b"") + len(c).to_bytes(4, "big") + c
                    for c, m in zip(colour, alpha, strict=True))
    return b"wxgf" + bytes([19, 0, 2]) + w.to_bytes(2, "big") + h.to_bytes(2, "big") + bytes(8) + body


class FakeDaemon:
    def __init__(self):
        self.messages: dict[str, dict] = {}
        self.threads: dict[str, dict] = {}
        self.contacts: dict[str, dict] = {}
        self.sends: list[tuple[dict, str]] = []
        self.uploads: list[tuple[str, bytes]] = []
        self.released_uploads: list[str] = []
        self.sticker_preparations: list[tuple[dict, str]] = []
        self.expired_sticker_preps: set[str] = set()
        self.sse_body = ""
        self.marked_read: list[str] = []
        self.avatar_refreshed: list[str] = []
        self.avatar_refresh_requests: list[tuple[str, dict]] = []
        self.avatar_require_room: dict[str, set[str]] = {}
        self.avatar_reject_room_id: bool = False
        self._avatar_ops: dict[str, dict] = {}
        self.missing_contacts: set[str] = set()
        self.avatar_op = {"id": "avop", "state": "succeeded"}
        self.avatar_lag = 0  # reads after a successful refresh that still miss (profile reader lag)
        self.avatar_bytes: dict[str, bytes] = {}  # optional per-user cached avatar bytes override
        self.avatar_latest_bytes: dict[str, bytes] = {}  # promoted into avatar_bytes on POST /avatars/{id}/refresh
        self.media: dict[str, list[dict]] = {}  # message id -> media assets (default: one available PNG)
        self.item_media: dict[tuple[str, str], list[dict]] = {}  # (message id, item id) -> media assets
        self.item_media_errors: dict[tuple[str, str], tuple[int, str]] = {}
        self.media_bytes: dict[str, tuple[bytes, str]] = {}  # asset id -> (bytes, content_type)
        self.media_content_range: bool = True  # /media/{id}/content serves native Range/If-Range/If-None-Match/HEAD
        self.media_content_errors: dict[str, tuple[int, str]] = {}  # asset id -> (status, error_code)
        self.content_requests: list[tuple[str, str | None]] = []  # (asset id, representation)
        self.content_methods: list[tuple[str, str]] = []  # (HTTP method, asset id)
        self.media_transfers: list[tuple[str, dict]] = []
        self.item_media_transfers: list[tuple[str, str, dict]] = []
        self.item_transfer_actual_variant: dict[str, str] = {}  # asset id -> overridden actualVariant on download
        self.transfer_fail_variants: set[str] = set()
        self.transfer_fail_reasons: dict[str, str] = {}
        self.transfer_jobs: dict[str, dict] = {}
        self.group_members: dict[str, list[dict]] = {}
        self.member_searches: list[tuple[str, str | None]] = []
        self.recalls: list[tuple[str, dict, str]] = []
        self.recall_error: tuple[int, str] | None = None
        self.recall_op = {"id": "rcop", "state": "succeeded"}
        # friend requests / contact settings
        self.requests: dict[str, dict] = {}
        self.request_calls: list[tuple[str, str, dict, str | None]] = []  # (method, path, body, idempotency key)
        self.contact_op = {"id": "ctop", "state": "succeeded"}
        self.wecom_marks_async = False  # when True, PATCH starred/blocked on @openim waits for sync
        self.discovery: dict = {}
        self.sync_rounds: list[dict] = []  # result of each POST contact-sync; [] = one complete round
        self.sync_remarks: dict[str, str] = {}  # remarks a full contact sync brings in
        self.contact_syncs = 0
        self.contact_searches: list[dict] = []
        self.media_errors: dict[str, str] = {}  # message id -> 409 error code for its media list
        self.card_avatars: dict[str, tuple[bytes, str] | tuple[int, str]] = {}
        self.card_avatar_requests: list[str] = []
        self.send_error: tuple[int, str] | None = None
        self.send_results: dict[str, dict] = {}
        self.send_state_override: dict | None = None
        self.self_wxid: str = "wxid_demo_self"
        self.forwards: list[tuple[dict, str]] = []
        self.forward_ops: dict[str, dict] = {}
        self.forward_ops_by_key: dict[str, dict] = {}
        self.forward_error: tuple[int, str] | list[tuple[int, str] | None] | None = None
        self.forward_op_override: dict | list[dict | None] | None = None
        self.daemon_version: str = "4.10.0"
        self.thread_list_queries: list[dict[str, str]] = []
        # personal profile (agent-wechat >= 4.10.0)
        self.profile_requests: list[dict[str, str]] = []
        self.profile_error: tuple[int, str] | Exception | None = None
        self.own_profile_override: dict | None = None
        self.own_avatar: tuple[bytes, str] | None = None
        self.own_avatar_missing: bool = False
        self.own_avatar_revision: str | None = None
        self.own_avatar_get_requests: int = 0
        self.own_avatar_uploads: list[tuple[bytes, str]] = []
        self.own_profile_patches: list[dict] = []
        self.own_qr_requests: list[tuple[str, str]] = []
        self.own_qr_version: int = 1
        self.own_qr_error: tuple[int, str] | None = None
        self.own_cover: tuple[bytes, str] | None = None
        self.own_cover_offset: int = 0
        self.own_cover_revision: str | None = None
        self.cover_get_requests: int = 0
        self.cover_uploads: list[tuple[bytes, str, str | None]] = []
        self.cover_error: tuple[int, str] | None = None
        # red packets (agent-wechat >= 4.7.0)
        self.red_packet_views: dict[str, dict] = {}
        self.red_packet_details: dict[tuple[str, int, str], dict] = {}
        self.red_packet_open_results: dict[str, dict] = {}
        self.red_packet_inspect_errors: dict[str, tuple[int, str] | Exception] = {}
        self.red_packet_open_errors: dict[str, tuple[int, str] | Exception] = {}
        self.red_packet_inspects: list[tuple[str, dict[str, str]]] = []
        self.red_packet_opens: list[str] = []
        # media batch (agent-wechat >= 4.8.0) & quoted media sends (agent-wechat >= 4.9.0)
        self.media_batch_error: tuple[int, str] | list[tuple[int, str] | None] | None = None
        self.media_batch_override: dict | list[dict | None] | None = None
        self.media_batch_jobs: dict[str, dict] = {}
        self.media_batch_retries: list[tuple[str, dict]] = []
        self.media_batch_retry_override: dict[str, dict] = {}
        self.media_batch_retry_errors: dict[str, tuple[int, str]] = {}
        self.media_quote_error: tuple[int, str] | list[tuple[int, str] | None] | None = None
        self.text_quote_error: tuple[int, str] | list[tuple[int, str] | None] | None = None
        self.media_job_override: dict | list[dict | None] | None = None
        self.media_job_results: dict[str, dict] = {}
        # outbound typing indicator (agent-wechat >= 4.8.0)
        self.typing_calls: list[tuple[str, dict]] = []
        self.typing_error: tuple[int, str] | None = None
        self.typing_status_override: dict[str, tuple[bool, str]] = {}
        # native WeChat voice transcription (agent-wechat >= 4.15.0)
        self.transcript_calls: list[str] = []
        self.transcript_results: dict[str, dict] = {}
        self.transcript_default: dict = {"provider": "wechat", "status": "done", "text": "你好，明天见。"}
        self.transcript_error: tuple[int, str | None] | None = None
        # native WeChat message translation (agent-wechat >= 4.15.0 #1441)
        self.translation_calls: list[tuple[str, str]] = []
        self.translation_clear_calls: list[str] = []
        self.translation_results: dict = {}
        self.translation_default: dict = {"provider": "wechat", "text": "你好，世界。", "to": "zh_CN"}
        self.translation_error: tuple[int, str | None] | None = None
        self.translation_clear_error: tuple[int, str | None] | None = None

    def add_thread(self, tid, name, kind="direct"):
        self.threads[tid] = {"id": tid, "accountId": ACC, "peerId": tid, "kind": kind, "displayName": name,
                             "unreadCount": 1, "readStateVersion": "v1"}

    def add_contact(self, cid, name, **extra):
        self.contacts[cid] = {"id": cid, "displayName": name, **extra}

    def add_request(self, rid, peer, name, message="hi", direction="incoming", actionable=True, **extra):
        self.requests[rid] = {"id": rid, "peerId": peer, "displayName": name, "direction": direction,
                              "message": message, "updatedAt": 1, "version": "v1", "isContact": False,
                              "actionable": actionable, "attention": actionable,
                              "state": "request_received" if direction == "incoming" else "request_sent",
                              "history": [], **extra}

    def add_message(self, mid, tid, body="hi", type_=1, direction="incoming", sender=None, server=None, **extra):
        self.messages[mid] = {"id": mid, "accountId": ACC, "threadId": tid, "serverId": server, "type": type_,
                              "senderId": sender or tid, "direction": direction, "body": body, **extra}

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret-token"
        path = request.url.path.removeprefix("/v1/")
        parts = path.split("/")
        m = request.method
        if path == "status" and m == "GET":
            return httpx.Response(200, json={
                "state": "ready",
                "version": {
                    "product": "agent-wechat",
                    "version": self.daemon_version,
                    "apiVersion": 1,
                    "backend": "native",
                    "capabilities": [],
                },
            })
        if path == "accounts":
            return httpx.Response(200, json={"items": [{"id": ACC, "alias": "me"}]})
        assert parts[:2] == ["accounts", ACC], path
        rest = parts[2:]
        if rest == ["profile"] and m == "GET":
            self.profile_requests.append(dict(request.url.params))
            if isinstance(self.profile_error, Exception):
                raise self.profile_error
            if isinstance(self.profile_error, tuple):
                st, code = self.profile_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            cover_avail = self.own_cover is not None
            cover_rev = self.own_cover_revision if cover_avail else None
            av_avail = not self.own_avatar_missing
            av_rev = self.own_avatar_revision if av_avail else None
            self_ct = self.contacts.get(self.self_wxid) or {}
            payload = {
                "accountId": ACC,
                "username": self.self_wxid,
                "alias": self_ct.get("alias") or "demo_self",
                "nickname": self_ct.get("nickname") or self_ct.get("displayName") or "Demo Self",
                "gender": "unspecified",
                "region": {"country": "", "province": "", "city": ""},
                "signature": self_ct.get("signature") or "",
                "patSuffix": "",
                "patSuffixVersion": 0,
                "avatarAvailable": av_avail,
                "avatarRevision": av_rev,
                "cover": {
                    "available": cover_avail,
                    "objectId": "100001" if cover_avail else None,
                    "offset": self.own_cover_offset if cover_avail else 0,
                    "revision": cover_rev,
                },
                "syncedAt": "2026-12-16T22:18:57Z",
            }
            if isinstance(self.own_profile_override, dict):
                payload.update(self.own_profile_override)
            return httpx.Response(200, json=payload)
        if rest == ["profile"] and m == "PATCH":
            body = json.loads(request.content) if request.content else {}
            self.own_profile_patches.append(body)
            if isinstance(self.profile_error, tuple):
                st, code = self.profile_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            cur = dict(self.own_profile_override or {})
            if "gender" in body and body["gender"] == "unspecified" and cur.get("gender") in ("male", "female"):
                return httpx.Response(400, json={"error": {"code": "gender_cannot_be_cleared"}})
            for k in ("nickname", "gender", "region", "signature", "patSuffix"):
                if k in body and body[k] is not None:
                    cur[k] = body[k]
                    if k == "patSuffix":
                        cur["patSuffixVersion"] = int(cur.get("patSuffixVersion") or 0) + 1
            self.own_profile_override = cur
            cover_avail = self.own_cover is not None
            av_avail = not self.own_avatar_missing
            self_ct = self.contacts.get(self.self_wxid) or {}
            payload = {
                "accountId": ACC,
                "username": self.self_wxid,
                "alias": self_ct.get("alias") or "demo_self",
                "nickname": self_ct.get("nickname") or self_ct.get("displayName") or "Demo Self",
                "gender": "unspecified",
                "region": {"country": "", "province": "", "city": ""},
                "signature": self_ct.get("signature") or "",
                "patSuffix": "",
                "patSuffixVersion": 0,
                "avatarAvailable": av_avail,
                "avatarRevision": self.own_avatar_revision if av_avail else None,
                "cover": {
                    "available": cover_avail,
                    "objectId": "100001" if cover_avail else None,
                    "offset": self.own_cover_offset if cover_avail else 0,
                    "revision": self.own_cover_revision if cover_avail else None,
                },
                "syncedAt": "2026-12-16T22:18:57Z",
            }
            payload.update(cur)
            return httpx.Response(200, json=payload)
        if rest == ["profile", "avatar"] and m == "GET":
            self.own_avatar_get_requests += 1
            if self.own_avatar_missing:
                return httpx.Response(404, json={"error": {"code": "own_avatar_not_set"}})
            if self.own_avatar is not None:
                raw, ctype = self.own_avatar
                return httpx.Response(200, content=raw, headers={"content-type": ctype})
            return httpx.Response(200, content=AVATAR, headers={"content-type": "image/png"})
        if rest == ["profile", "avatar"] and m == "PUT":
            raw = bytes(request.content or b"")
            ctype = request.headers.get("content-type") or ""
            self.own_avatar_uploads.append((raw, ctype))
            if isinstance(self.profile_error, tuple):
                st, code = self.profile_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            self.own_avatar_missing = False
            self.own_avatar = (raw, ctype or "image/png")
            self.own_avatar_revision = f"av-rev-{len(self.own_avatar_uploads)}"
            cover_avail = self.own_cover is not None
            self_ct = self.contacts.get(self.self_wxid) or {}
            payload = {
                "accountId": ACC,
                "username": self.self_wxid,
                "alias": self_ct.get("alias") or "demo_self",
                "nickname": self_ct.get("nickname") or self_ct.get("displayName") or "Demo Self",
                "gender": "unspecified",
                "region": {"country": "", "province": "", "city": ""},
                "signature": self_ct.get("signature") or "",
                "patSuffix": "",
                "patSuffixVersion": 0,
                "avatarAvailable": True,
                "avatarRevision": self.own_avatar_revision,
                "cover": {
                    "available": cover_avail,
                    "objectId": "100001" if cover_avail else None,
                    "offset": self.own_cover_offset if cover_avail else 0,
                    "revision": self.own_cover_revision if cover_avail else None,
                },
                "syncedAt": "2026-12-16T22:18:57Z",
            }
            if isinstance(self.own_profile_override, dict):
                payload.update(self.own_profile_override)
            return httpx.Response(200, json=payload)
        if rest == ["profile", "qr-code"] and m == "GET":
            style = request.url.params.get("style") or "classic"
            self.own_qr_requests.append(("GET", style))
            if self.own_qr_error:
                st, code = self.own_qr_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            return httpx.Response(
                200,
                content=AVATAR,
                headers={
                    "content-type": "image/png",
                    "x-qr-code-url": f"https://u.wechat.com/qr-{style}-v{self.own_qr_version}",
                    "x-qr-code-footer": quote("扫一扫上面的二维码图案，加我为朋友。", safe=""),
                },
            )
        if rest == ["profile", "qr-code", "reset"] and m == "POST":
            style = request.url.params.get("style") or "classic"
            self.own_qr_requests.append(("POST", style))
            if self.own_qr_error:
                st, code = self.own_qr_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            self.own_qr_version += 1
            return httpx.Response(
                200,
                content=AVATAR,
                headers={
                    "content-type": "image/png",
                    "x-qr-code-url": f"https://u.wechat.com/qr-{style}-v{self.own_qr_version}",
                    "x-qr-code-footer": quote("扫一扫上面的二维码图案，加我为朋友。", safe=""),
                },
            )
        if rest == ["profile", "cover"] and m == "GET":
            self.cover_get_requests += 1
            if self.cover_error:
                st, code = self.cover_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            if self.own_cover is None:
                return httpx.Response(404, json={"error": {"code": "own_cover_not_set"}})
            raw, ctype = self.own_cover
            return httpx.Response(200, content=raw, headers={"content-type": ctype})
        if rest == ["profile", "cover"] and m == "PUT":
            raw = bytes(request.content or b"")
            ctype = request.headers.get("content-type") or ""
            off_raw = request.url.params.get("offset")
            self.cover_uploads.append((raw, ctype, off_raw))
            if self.cover_error:
                st, code = self.cover_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            self.own_cover = (raw, ctype or "image/jpeg")
            self.own_cover_offset = int(round(float(off_raw) * 10000)) if off_raw is not None else 0
            self.own_cover_revision = f"rev-{len(self.cover_uploads)}"
            payload = {
                "accountId": ACC,
                "username": self.self_wxid,
                "alias": "demo_self",
                "nickname": "Demo Self",
                "gender": "unspecified",
                "region": {"country": "", "province": "", "city": ""},
                "signature": "",
                "patSuffix": "",
                "patSuffixVersion": 0,
                "avatarAvailable": False,
                "avatarRevision": None,
                "cover": {
                    "available": True,
                    "objectId": "100002",
                    "offset": self.own_cover_offset,
                    "revision": self.own_cover_revision,
                },
                "syncedAt": "2026-12-16T22:18:57Z",
            }
            if isinstance(self.own_profile_override, dict):
                payload.update(self.own_profile_override)
            return httpx.Response(200, json=payload)
        if rest[0] == "messages" and len(rest) == 2:
            msg_obj = self.messages.get(rest[1])
            return httpx.Response(200, json=msg_obj) if msg_obj is not None else httpx.Response(
                404, json={"error": {"code": "not_found"}},
            )
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "card-avatar" and m == "GET":
            mid = rest[1]
            self.card_avatar_requests.append(mid)
            entry = self.card_avatars.get(mid)
            if entry is None:
                return httpx.Response(404, json={"error": {"code": "contact_card_avatar_unavailable"}})
            if isinstance(entry[0], int):
                return httpx.Response(entry[0], json={"error": {"code": entry[1]}})
            raw, ctype = entry
            return httpx.Response(200, content=raw, headers={"content-type": ctype})
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "red-packet" and m == "GET":
            mid = rest[1]
            params = dict(request.url.params)
            self.red_packet_inspects.append((mid, params))
            err = self.red_packet_inspect_errors.get(mid)
            if isinstance(err, Exception):
                raise err
            if isinstance(err, tuple):
                st, code = err
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            offset_raw = params.get("offset")
            before_ts = params.get("beforeTimestamp") or ""
            limit_raw = params.get("limit")
            if offset_raw is not None:
                if not offset_raw.isdigit() or not before_ts:
                    return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
            if limit_raw is not None:
                if not limit_raw.isdigit() or not (1 <= int(limit_raw) <= 50):
                    return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
            if params.get("detail") == "true" or offset_raw is not None:
                off = int(offset_raw) if offset_raw is not None else 0
                det = self.red_packet_details.get((mid, off, before_ts))
                if det is None and off == 0 and not before_ts:
                    det = self.red_packet_views.get(mid)
                if det is not None:
                    return httpx.Response(200, json=det)
                return httpx.Response(404, json={"error": {"code": "not_found", "retryable": False}})
            view = self.red_packet_views.get(mid)
            if view is not None:
                return httpx.Response(200, json=view)
            return httpx.Response(404, json={"error": {"code": "not_found", "retryable": False}})
        if rest[0] == "messages" and len(rest) == 4 and rest[2] == "red-packet" and rest[3] == "open" and m == "POST":
            mid = rest[1]
            self.red_packet_opens.append(mid)
            err = self.red_packet_open_errors.get(mid)
            if isinstance(err, Exception):
                raise err
            if isinstance(err, tuple):
                st, code = err
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            res = self.red_packet_open_results.get(mid)
            if res is not None:
                return httpx.Response(200, json=res)
            return httpx.Response(404, json={"error": {"code": "not_found", "retryable": False}})
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "recall" and m == "POST":
            if self.recall_error:
                st, code = self.recall_error
                return httpx.Response(st, json={"error": {"code": code}})
            body = json.loads(request.content)
            self.recalls.append((rest[1], body, request.headers["idempotency-key"]))
            return httpx.Response(202, json={"id": "rcop", "state": "queued"})
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "transcript" and m == "POST":
            mid = rest[1]
            self.transcript_calls.append(mid)
            if self.transcript_error:
                st, code = self.transcript_error
                if code is None:
                    return httpx.Response(st)
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            msg = self.messages.get(mid)
            if msg is None:
                return httpx.Response(404, json={"error": {"code": "message_not_found", "retryable": False}})
            if msg.get("type") != 34:
                return httpx.Response(400, json={"error": {"code": "voice_message_required", "retryable": False}})
            res = dict(self.transcript_results.get(mid, self.transcript_default))
            if str(res.get("status") or "").lower() == "done" and str(res.get("text") or "").strip():
                msg["transcript"] = res
            return httpx.Response(200, json=res)
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "translation" and m == "POST":
            mid = rest[1]
            body = json.loads(request.content) if request.content else {}
            to = str(body.get("to") or "")
            self.translation_calls.append((mid, to))
            if self.translation_error:
                st, code = self.translation_error
                if code is None:
                    return httpx.Response(st)
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            valid_langs = {
                "zh_CN", "zh_TW", "zh_HK", "en", "id", "ms", "es", "ko", "it",
                "ja", "pt", "ru", "th", "vi", "ar", "tr", "de", "fr",
            }
            if set(body.keys()) != {"to"} or to not in valid_langs:
                return httpx.Response(400, json={"error": {"code": "invalid_translation_language", "retryable": False}})
            msg = self.messages.get(mid)
            if msg is None:
                return httpx.Response(404, json={"error": {"code": "message_not_found", "retryable": False}})
            override = self.translation_results.get((mid, to))
            if override is None:
                override = self.translation_results.get(mid)
            if isinstance(override, tuple):
                st, code = override
                if code is None:
                    return httpx.Response(st)
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            mtype = msg.get("type")
            if mtype == 34:
                tr = msg.get("transcript")
                if not isinstance(tr, dict) or str(tr.get("status") or "").lower() != "done" or not str(tr.get("text") or "").strip():
                    return httpx.Response(400, json={"error": {"code": "voice_transcript_required", "retryable": False}})
                src_text = str(tr.get("text") or "").strip()
            elif mtype == 1 or (mtype == 49 and msg.get("appMessageType") == 57):
                src_text = str(msg.get("body") or "").strip()
                if not src_text:
                    return httpx.Response(400, json={"error": {"code": "translation_text_required", "retryable": False}})
            else:
                return httpx.Response(400, json={"error": {"code": "translation_text_required", "retryable": False}})
            if len(src_text.encode("utf-8")) > 16384:
                return httpx.Response(400, json={"error": {"code": "translation_text_too_long", "retryable": False}})
            res = dict(override if isinstance(override, dict) else self.translation_default)
            res.setdefault("provider", "wechat")
            res["to"] = res.get("to") or to
            msg["translation"] = res
            return httpx.Response(200, json=res)
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "translation" and m == "DELETE":
            mid = rest[1]
            self.translation_clear_calls.append(mid)
            if self.translation_clear_error:
                st, code = self.translation_clear_error
                if code is None:
                    return httpx.Response(st)
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            msg = self.messages.get(mid)
            if msg is None:
                return httpx.Response(404, json={"error": {"code": "message_not_found", "retryable": False}})
            msg.pop("translation", None)
            return httpx.Response(200, json={"messageId": mid})
        if rest[:2] == ["operations", "rcop"]:
            return httpx.Response(200, json=self.recall_op)
        if rest[0] == "messages" and len(rest) == 5 and rest[2] == "items" and rest[4] == "media" and m == "GET":
            key = (rest[1], rest[3])
            if key in self.item_media_errors:
                st, code = self.item_media_errors[key]
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            return httpx.Response(200, json={"items": self.item_media.get(key, [])})
        if rest[0] == "messages" and len(rest) == 5 and rest[2] == "items" and rest[4] == "media-transfers" and m == "POST":
            body = json.loads(request.content)
            mid, item_id = rest[1], rest[3]
            if body.get("messageId") != mid:
                return httpx.Response(400, json={"error": {"code": "message_identity_mismatch", "retryable": False}})
            self.item_media_transfers.append((mid, item_id, body))
            jid = f"itemdljob{len(self.item_media_transfers)}"
            q = body.get("quality")
            if q in self.transfer_fail_variants or q in self.transfer_fail_reasons:
                self.transfer_jobs[jid] = {
                    "id": jid, "state": "failed", "reason": self.transfer_fail_reasons.get(q, "cdn_failed"),
                }
            else:
                for a in self.item_media.get((mid, item_id), []):
                    if (body.get("assetId") and a.get("id") == body["assetId"]) or (
                        not body.get("assetId") and q in (a.get("variant"), "best")
                    ):
                        a["state"] = "available"
                        aid = str(a.get("id") or "")
                        a["actualVariant"] = self.item_transfer_actual_variant.get(aid, a.get("variant"))
                        self.media_content_errors.pop(aid, None)
                        break
                self.transfer_jobs[jid] = {"id": jid, "state": "available"}
            return httpx.Response(202, json={"id": jid, "state": "queued"})
        if rest[0] == "messages" and len(rest) == 3 and rest[2] == "media-transfers" and m == "POST":
            body = json.loads(request.content)
            mid = rest[1]
            self.media_transfers.append((mid, body))
            jid = f"dljob{len(self.media_transfers)}"
            q = body.get("quality")
            if q in self.transfer_fail_variants or q in self.transfer_fail_reasons:
                self.transfer_jobs[jid] = {
                    "id": jid, "state": "failed", "reason": self.transfer_fail_reasons.get(q, "cdn_failed"),
                }
            else:
                for a in self.media.get(mid, []):
                    if (body.get("assetId") and a.get("id") == body["assetId"]) or (
                        not body.get("assetId") and q in (a.get("variant"), "best")
                    ):
                        a["state"] = "available"
                        a.setdefault("actualVariant", a.get("variant"))
                        self.media_content_errors.pop(str(a.get("id") or ""), None)
                        break
                self.transfer_jobs[jid] = {"id": jid, "state": "available"}
            return httpx.Response(202, json={"id": jid, "state": "queued"})
        if rest[0] == "messages" and rest[2] == "media" and rest[1] in self.media_errors:
            return httpx.Response(409, json={"error": {"code": self.media_errors[rest[1]], "retryable": False}})
        if rest[0] == "messages" and rest[2] == "media" and rest[1] in self.media:
            return httpx.Response(200, json={"items": self.media[rest[1]]})
        if rest[0] == "messages" and rest[2] == "media":
            return httpx.Response(200, json={"items": [{"id": "asset-" + rest[1], "state": "available",
                                                        "variant": "original", "actualVariant": "original",
                                                        "contentType": "image/png", "byteLength": 4,
                                                        "filename": "pic.png"}]})
        if rest[0] == "media" and rest[2] == "content":
            representation = request.url.params.get("representation")
            self.content_requests.append((rest[1], representation))
            self.content_methods.append((m, rest[1]))
            if rest[1] in self.media_content_errors:
                st, code = self.media_content_errors[rest[1]]
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            if representation and f"{rest[1]}#{representation}" in self.media_bytes:
                raw, ctype = self.media_bytes[f"{rest[1]}#{representation}"]
            elif rest[1] in self.media_bytes:
                raw, ctype = self.media_bytes[rest[1]]
            else:
                raw, ctype = b"\x89PNG", "image/png"
            if self.media_content_range or m == "HEAD":
                from bridge.webapp.media import _parse_single_range

                etag = f'"asset-{rest[1]}"'
                hdrs = {"content-type": ctype, "accept-ranges": "bytes", "etag": etag}
                range_hdr = request.headers.get("range")
                if_range = request.headers.get("if-range")
                inm = request.headers.get("if-none-match")
                if not range_hdr and inm and (inm.strip() == etag or inm.strip() == "*"):
                    return httpx.Response(304, headers={"accept-ranges": "bytes", "etag": etag})
                if range_hdr and (not if_range or if_range.strip() == etag):
                    total = len(raw)
                    rng = _parse_single_range(range_hdr, total)
                    if rng == "invalid":
                        return httpx.Response(
                            416,
                            headers={"accept-ranges": "bytes", "content-range": f"bytes */{total}", "etag": etag},
                        )
                    if rng is not None:
                        s_i, e_i = rng
                        piece = raw[s_i:e_i + 1]
                        hdrs["content-range"] = f"bytes {s_i}-{e_i}/{total}"
                        hdrs["content-length"] = str(len(piece))
                        return httpx.Response(206, content=b"" if m == "HEAD" else piece, headers=hdrs)
                hdrs["content-length"] = str(len(raw))
                return httpx.Response(200, content=b"" if m == "HEAD" else raw, headers=hdrs)
            return httpx.Response(200, content=raw, headers={"content-type": ctype})
        if rest[0] == "threads" and len(rest) == 1:
            self.thread_list_queries.append(dict(request.url.params))
            limit = int(request.url.params.get("limit", "20"))
            items = list(self.threads.values())
            if "folded" in request.url.params:
                want = request.url.params["folded"].lower() == "true"
                items = [t for t in items if bool(t.get("folded")) is want]
            return httpx.Response(200, json={"items": items[:limit]})
        if rest[0] == "threads" and len(rest) == 2:
            t = self.threads.get(rest[1])
            return httpx.Response(200, json=t) if t else httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest[0] == "threads" and len(rest) == 3 and rest[2] == "messages":
            items = [m for m in self.messages.values() if m.get("threadId") == rest[1]]
            return httpx.Response(200, json={"items": items})
        if rest[0] == "threads" and len(rest) == 3 and rest[2] == "typing" and m == "PUT":
            body = json.loads(request.content) if request.content else {}
            tid = rest[1]
            self.typing_calls.append((tid, body))
            if self.typing_error:
                st, code = self.typing_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            unknown = set(body) - {"active", "mode"}
            if unknown or not isinstance(body.get("active"), bool):
                return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
            mode = body.get("mode", "typing")
            if mode not in ("typing", "recording"):
                return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
            if tid in self.typing_status_override:
                delivered, status = self.typing_status_override[tid]
            elif "@" in tid or tid.startswith("gh_") or tid in ("filehelper", "weixin"):
                delivered, status = False, "unsupported_thread"
            else:
                delivered, status = True, "sent"
            return httpx.Response(200, json={
                "threadId": tid,
                "active": body["active"],
                "mode": mode,
                "delivered": delivered,
                "status": status,
            })
        if rest[0] == "threads" and rest[2] == "read-state":
            self.marked_read.append(rest[1])
            return httpx.Response(200, json={})
        if rest[0] == "avatars" and len(rest) == 3 and m == "POST":  # .../refresh
            body = json.loads(request.content) if request.content else {}
            if self.avatar_reject_room_id and "roomId" in body:
                return httpx.Response(400, json={"error": {"code": "invalid_avatar_request"}})
            self.avatar_refresh_requests.append((rest[1], body))
            req_rooms = self.avatar_require_room.get(rest[1])
            op_id = f"avop-{len(self.avatar_refresh_requests)}"
            if req_rooms is not None and body.get("roomId") not in req_rooms:
                self._avatar_ops[op_id] = {
                    "id": op_id,
                    "state": "failed",
                    "result": {"code": "openim_contact_failed", "serviceCode": -1},
                }
            else:
                self.avatar_refreshed.append(rest[1])
                if self.avatar_op["state"] == "succeeded" and rest[1] in self.avatar_latest_bytes:
                    self.avatar_bytes[rest[1]] = self.avatar_latest_bytes[rest[1]]
                self._avatar_ops[op_id] = dict(self.avatar_op, id=op_id)
            return httpx.Response(202, json={"id": op_id, "state": "running"})
        if rest[0] == "operations" and len(rest) == 2 and (rest[1] == "avop" or rest[1].startswith("avop-")):
            return httpx.Response(200, json=self._avatar_ops.get(rest[1], self.avatar_op))
        if rest[0] == "avatars":
            if rest[1] in self.avatar_refreshed and self.avatar_op["state"] == "succeeded":
                if self.avatar_lag:
                    self.avatar_lag -= 1
                    return httpx.Response(404, json={"error": {"code": "avatar_unavailable"}})
                body_bytes = self.avatar_bytes.get(rest[1], AVATAR)
                return httpx.Response(200, content=body_bytes, headers={"content-type": "image/png"})
            return httpx.Response(404, json={"error": {"code": "avatar_unavailable"}})
        if rest[0] == "groups" and len(rest) == 1:
            q = (request.url.params.get("search") or "").lower()
            items = [t for t in self.threads.values() if t.get("kind") == "group" and (
                not q or q in (t.get("displayName") or "").lower() or q in t["id"].lower())]
            return httpx.Response(200, json={"items": items})
        if rest[0] == "groups" and len(rest) == 2 and m == "GET":
            g = self.threads.get(rest[1])
            if g and g.get("kind") == "group":
                return httpx.Response(200, json={"roomId": g["id"], "isInGroup": True, "savedToContacts": False, **g})
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest[0] == "groups" and len(rest) == 3 and rest[2] == "members":
            limit_raw = request.url.params.get("limit")
            if limit_raw is not None:
                lim = int(limit_raw)
                if lim == 0 or lim > 200:
                    return httpx.Response(400, json={"error": {"code": "invalid_request"}})
            search = request.url.params.get("search")
            self.member_searches.append((rest[1], search))
            members = list(self.group_members.get(rest[1], []))
            if search:
                terms = search.lower().split()
                members = [m for m in members if all(
                    any(
                        term in str(m.get(k) or "").lower()
                        for k in ("id", "username", "displayName", "roomDisplayName", "nickname", "alias", "mentionName")
                    )
                    for term in terms
                )]
            cur = request.url.params.get("cursor")
            if cur is None and len(members) > 2:
                return httpx.Response(200, json={"items": members[:2], "nextCursor": "p2"})
            if cur == "p2":
                return httpx.Response(200, json={"items": members[2:], "nextCursor": None})
            return httpx.Response(200, json={"items": members, "nextCursor": None})
        if rest[0] == "groups" and len(rest) >= 4 and rest[2] == "members":
            if rest[1] in self.group_members:
                uid = rest[3]
                mem = next(
                    (x for x in self.group_members[rest[1]] if x.get("id") == uid or x.get("username") == uid),
                    None,
                )
                if mem is not None:
                    return httpx.Response(200, json={"state": "present", "member": mem})
                return httpx.Response(200, json={"state": "unconfirmed", "member": None})
            return httpx.Response(200, json={"state": "present", "member": {"displayName": "Alice in group"}})
        if rest[0] == "contact-requests" and len(rest) == 1 and m == "GET":
            params = dict(request.url.params)
            items = list(self.requests.values())
            if params.get("direction"):
                items = [r for r in items if r["direction"] == params["direction"]]
            if params.get("actionable"):
                items = [r for r in items if r["actionable"] == (params["actionable"] == "true")]
            pending = sum(1 for r in self.requests.values() if r["direction"] == "incoming" and r["actionable"])
            limit = int(params.get("limit", "20"))
            return httpx.Response(200, json={"items": items[:limit] + [{"id": "gone", "deleted": True}],
                                             "pendingIncomingCount": pending, "nextCursor": None})
        if rest[0] in ("contact-requests", "search", "contacts") and m in ("POST", "PATCH", "DELETE"):
            body = json.loads(request.content) if request.content else {}
            self.request_calls.append((m, "/".join(rest), body, request.headers.get("idempotency-key")))
            if rest == ["search", "contacts"]:
                if isinstance(self.discovery, tuple):
                    st, code = self.discovery
                    return httpx.Response(st, json={"error": {"code": code}})
                return httpx.Response(200, json={"displayName": body["query"], **self.discovery})
            if rest[0] == "contact-requests" and len(rest) >= 2:
                req = self.requests.get(rest[1])
                if req is None:
                    return httpx.Response(404, json={"error": {"code": "not_found"}})
                if body.get("expectedVersion") != req["version"]:
                    return httpx.Response(412, json={"error": {"code": "stale_contact_request"}})
            if rest[0] == "contacts" and m == "PATCH":
                cur = self.contacts.get(rest[1]) or {}
                if body.get("expectedVersion") != cur.get("privacyVersion"):
                    return httpx.Response(412, json={"error": {"code": "stale_contact_privacy"}})
            if self.contact_op["state"] == "succeeded":
                if rest[0] == "contact-requests" and len(rest) == 3:  # accept
                    req["state"], req["actionable"], req["isContact"] = "contact", False, True
                elif rest[0] == "contact-requests" and len(rest) == 2:  # delete
                    del self.requests[rest[1]]
                elif rest[0] == "contacts" and m == "PATCH" and "remark" in body:
                    cur.update(remark=body["remark"], displayName=body["remark"] or cur.get("nickname"))
                elif rest[0] == "contacts" and m == "PATCH" and "starred" in body:
                    if not (self.wecom_marks_async and rest[1].endswith("@openim")):
                        cur["starred"] = bool(body["starred"])
                        cur["privacyVersion"] = str(cur.get("privacyVersion") or "") + "x"
                elif rest[0] == "contacts" and m == "PATCH" and "blocked" in body:
                    if not (self.wecom_marks_async and rest[1].endswith("@openim")):
                        cur["blocked"] = bool(body["blocked"])
                        cur["privacyVersion"] = str(cur.get("privacyVersion") or "") + "x"
                elif rest[0] == "contacts" and m == "PATCH":
                    cur["privacy"] = body["privacy"]
                    cur["privacyVersion"] = str(cur.get("privacyVersion") or "") + "x"
                elif rest[0] == "contacts" and m == "DELETE":
                    self.contacts.setdefault(rest[1], {"id": rest[1]})["relation"] = "non_contact"
            return httpx.Response(202, json={"id": "ctop", "state": "queued"})
        if rest[:2] == ["operations", "ctop"]:
            return httpx.Response(200, json=self.contact_op)
        if rest == ["contact-sync"] and m == "POST":
            self.contact_syncs += 1
            result = self.sync_rounds.pop(0) if self.sync_rounds else {"complete": True}
            if result.get("complete"):
                for cid, remark in self.sync_remarks.items():
                    self.contacts.setdefault(cid, {"id": cid}).update(remark=remark, displayName=remark)
            return httpx.Response(202, json={"id": "syncop", "state": "succeeded", "result": result})
        if rest[0] == "contact-requests" and len(rest) == 2:
            req = self.requests.get(rest[1])
            return httpx.Response(200, json=req) if req else httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest[0] == "contacts" and len(rest) == 1:
            params = dict(request.url.params)
            self.contact_searches.append(params)
            q = (params.get("search") or "").lower()
            pool = {
                **{k: v for k, v in self.threads.items() if v.get("kind") != "group" and k not in self.missing_contacts},
                **{k: v for k, v in self.contacts.items() if k not in self.missing_contacts},
            }
            items = [
                c for c in pool.values()
                if not q or any(
                    q in str(c.get(k) or "").lower()
                    for k in ("displayName", "remark", "nickname", "alias", "id")
                )
            ]
            if params.get("relation", "friend") != "all":
                items = [c for c in items if c.get("relation", "friend") == params.get("relation", "friend")]
            if params.get("blocked") in ("true", "false"):
                want_blocked = params["blocked"] == "true"
                items = [c for c in items if bool(c.get("blocked")) is want_blocked]
            return httpx.Response(200, json={"items": items})
        if rest[0] == "contacts":
            if rest[1] in self.missing_contacts:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            if rest[1] in self.contacts:
                return httpx.Response(200, json=self.contacts[rest[1]])
            return httpx.Response(200, json={"id": rest[1], "displayName": "Contact " + rest[1]})
        if rest[0] == "uploads" and m == "POST":
            self.uploads.append((request.headers["content-type"], request.content))
            return httpx.Response(201, json={"id": f"src{len(self.uploads)}", "name": "x", "mediaType": "image/gif"})
        if rest[0] == "uploads" and len(rest) == 2 and m == "DELETE":
            self.released_uploads.append(rest[1])
            return httpx.Response(204)
        if rest[0] == "sticker-preparations" and m == "POST":
            body = json.loads(request.content)
            self.sticker_preparations.append((body, request.headers["idempotency-key"]))
            pid = f"prep{len(self.sticker_preparations)}"
            return httpx.Response(202, json={"id": pid, "kind": "sticker_prepare", "state": "queued"})
        if rest[0] == "sticker-preparations" and m == "GET":
            return httpx.Response(200, json={"id": rest[1], "kind": "sticker_prepare", "state": "available",
                                             "result": {"id": rest[1], "width": 240, "height": 240}})
        if rest[0] == "sends" and m == "POST":
            if self.send_error:
                st, code = self.send_error
                return httpx.Response(st, json={"error": {"code": code}})
            body = json.loads(request.content)
            if body.get("quote") is not None:
                if body.get("kind") in ("file", "share", "music", "contact_card", "location", "group_note", "pat"):
                    return httpx.Response(
                        400, json={"error": {"code": "unsupported_quote_send_kind", "retryable": False}},
                    )
                if body.get("kind") == "voice" and isinstance(body["quote"], dict) and "partial" in body["quote"]:
                    return httpx.Response(
                        400, json={"error": {"code": "quote_partial_text_unsupported", "retryable": False}},
                    )
                if body.get("kind") == "text":
                    tq_err = (
                        self.text_quote_error.pop(0)
                        if isinstance(self.text_quote_error, list) and self.text_quote_error
                        else (None if isinstance(self.text_quote_error, list) else self.text_quote_error)
                    )
                    if tq_err:
                        st, code = tq_err
                        return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
                if body.get("kind") in ("image", "video", "voice", "sticker", "media_batch"):
                    mq_err = (
                        self.media_quote_error.pop(0)
                        if isinstance(self.media_quote_error, list) and self.media_quote_error
                        else (None if isinstance(self.media_quote_error, list) else self.media_quote_error)
                    )
                    if mq_err:
                        st, code = mq_err
                        return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            if body.get("kind") == "location":
                unknown = set(body) - {"kind", "threadId", "latitude", "longitude", "name", "address", "coordinateSystem"}
                lat, lon = body.get("latitude"), body.get("longitude")
                name, addr = body.get("name"), body.get("address")
                cs = body.get("coordinateSystem", "wgs84")
                bad_lat = not isinstance(lat, (int, float)) or isinstance(lat, bool) or not (-90 <= lat <= 90)
                bad_lon = not isinstance(lon, (int, float)) or isinstance(lon, bool) or not (-180 <= lon <= 180)
                bad_name = (
                    not isinstance(name, str)
                    or not name.strip()
                    or len(name.encode("utf-8")) > 4096
                    or any(c in "\r\n" or ord(c) < 32 for c in name)
                )
                bad_addr = addr is not None and (
                    not isinstance(addr, str)
                    or len(addr.encode("utf-8")) > 4096
                    or any(c in "\r\n" or ord(c) < 32 for c in addr)
                )
                if unknown or bad_lat or bad_lon or bad_name or bad_addr or cs not in ("wgs84", "gcj02"):
                    return httpx.Response(
                        400, json={"error": {"code": "invalid_location_request", "retryable": False}},
                    )
            if body.get("kind") == "sticker":
                pid = (body.get("source") or {}).get("preparationId")
                if pid in self.expired_sticker_preps:
                    self.expired_sticker_preps.discard(pid)
                    return httpx.Response(410, json={"error": {"code": "sticker_preparation_expired"}})
            if body.get("kind") == "media_batch":
                err_spec = (
                    self.media_batch_error.pop(0)
                    if isinstance(self.media_batch_error, list) and self.media_batch_error
                    else (None if isinstance(self.media_batch_error, list) else self.media_batch_error)
                )
                if err_spec:
                    st, code = err_spec
                    return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
                items = list(body.get("items") or [])
                if not (2 <= len(items) <= 99):
                    return httpx.Response(400, json={"error": {"code": "invalid_media_batch", "retryable": False}})
                if body.get("asSet") and len(items) < 3:
                    return httpx.Response(400, json={"error": {"code": "media_set_too_small", "retryable": False}})
                for it in items:
                    if it.get("kind") not in ("image", "video") or not it.get("sourceId"):
                        return httpx.Response(400, json={"error": {"code": "invalid_media_batch", "retryable": False}})
                    if it.get("kind") == "image" and "videoQuality" in it:
                        return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
                    if it.get("kind") == "video" and "imageQuality" in it:
                        return httpx.Response(400, json={"error": {"code": "invalid_request", "retryable": False}})
                self.sends.append((body, request.headers["idempotency-key"]))
                n = len(self.sends)
                jid = f"batchjob{n}"
                ov = (
                    self.media_batch_override.pop(0)
                    if isinstance(self.media_batch_override, list) and self.media_batch_override
                    else (None if isinstance(self.media_batch_override, list) else self.media_batch_override)
                )
                if ov is not None:
                    settled = {"id": jid, "kind": "send_batch", **ov}
                else:
                    as_set = bool(body.get("asSet"))
                    outcomes = []
                    msg_ids = []
                    for idx, it in enumerate(items):
                        lid = f"local-batch-{n}-{idx}"
                        sid = f"88{n}{idx:02d}"
                        msg_ids.append(lid)
                        outcomes.append({
                            "index": idx,
                            "kind": it["kind"],
                            "sourceId": it["sourceId"],
                            "jobId": f"subjob-{n}-{idx}",
                            "state": "accepted",
                            "serverMessageId": sid,
                            "messageId": lid,
                            "reason": None,
                            "retryable": False,
                        })
                    settled = {
                        "id": jid,
                        "kind": "send_batch",
                        "state": "succeeded",
                        "result": {
                            "messageIds": msg_ids,
                            "mediaGroup": {"id": f"grp-{n}", "count": len(items)} if as_set else None,
                            "items": outcomes,
                        },
                    }
                self.media_batch_jobs[jid] = settled
                return httpx.Response(202, json={"id": jid, "kind": "send_batch", "state": "queued"})
            self.sends.append((body, request.headers["idempotency-key"]))
            n = len(self.sends)
            if body.get("kind") == "location":
                unknown = set(body) - {"kind", "threadId", "latitude", "longitude", "name", "address", "coordinateSystem"}
                lat, lon = body.get("latitude"), body.get("longitude")
                name, addr = body.get("name"), body.get("address")
                cs = body.get("coordinateSystem", "wgs84")
                bad_lat = not isinstance(lat, (int, float)) or isinstance(lat, bool) or not (-90 <= lat <= 90)
                bad_lon = not isinstance(lon, (int, float)) or isinstance(lon, bool) or not (-180 <= lon <= 180)
                bad_name = (
                    not isinstance(name, str)
                    or not name.strip()
                    or len(name.encode("utf-8")) > 4096
                    or any(c in "\r\n" or ord(c) < 32 for c in name)
                )
                bad_addr = addr is not None and (
                    not isinstance(addr, str)
                    or len(addr.encode("utf-8")) > 4096
                    or any(c in "\r\n" or ord(c) < 32 for c in addr)
                )
                if unknown or bad_lat or bad_lon or bad_name or bad_addr or cs not in ("wgs84", "gcj02"):
                    return httpx.Response(
                        400, json={"error": {"code": "invalid_location_request", "retryable": False}},
                    )
            if body.get("kind") == "sticker":
                jid = f"stjob{n}"
                ov = (
                    self.media_job_override.pop(0)
                    if isinstance(self.media_job_override, list) and self.media_job_override
                    else (None if isinstance(self.media_job_override, list) else self.media_job_override)
                )
                if ov is not None:
                    self.media_job_results[jid] = {"id": jid, "kind": "sticker_send", **ov}
                return httpx.Response(202, json={"id": jid, "state": "queued", "kind": "sticker_send"})
            if "sourceId" in body:
                jid = f"job{n}"
                ov = (
                    self.media_job_override.pop(0)
                    if isinstance(self.media_job_override, list) and self.media_job_override
                    else (None if isinstance(self.media_job_override, list) else self.media_job_override)
                )
                if ov is not None:
                    self.media_job_results[jid] = {"id": jid, "kind": "send", **ov}
                return httpx.Response(202, json={"id": jid, "state": "queued", "kind": "send"})
            send_id = f"send{n}"
            if body.get("kind") == "pat":
                local_id = f"local-pat-{n}"
                server_id = f"90{n}"
                tid = body["threadId"]
                uid = body["userId"]
                is_self = uid == self.self_wxid
                target_name = "自己" if is_self else uid
                if not is_self:
                    if uid in self.contacts:
                        target_name = self.contacts[uid].get("displayName") or target_name
                    else:
                        for gm in self.group_members.get(tid, []):
                            if gm.get("id") == uid:
                                target_name = gm.get("displayName") or gm.get("nickname") or target_name
                                break
                        else:
                            if uid in self.threads:
                                target_name = self.threads[uid].get("displayName") or target_name
                self.messages[local_id] = {
                    "id": local_id,
                    "accountId": ACC,
                    "threadId": tid,
                    "serverId": server_id,
                    "type": 49,
                    "appMessageType": 62,
                    "senderId": self.self_wxid,
                    "direction": "outgoing",
                    "body": f"我 拍了拍 {target_name}",
                    "summary": {
                        "kind": "pat",
                        "fromId": self.self_wxid,
                        "pattedId": uid,
                        "targetsSelf": is_self,
                    },
                }
                self.send_results[send_id] = {
                    "id": send_id,
                    "state": "accepted",
                    "serverId": server_id,
                    "serverMessageId": server_id,
                    "localMessageId": local_id,
                }
            elif body.get("kind") == "group_note":
                local_id = f"local-gn-{n}"
                server_id = f"90{n}"
                tid = body["threadId"]
                entry_text = body.get("text", "")
                if jid := body.get("joinMessageId"):
                    orig = self.messages.get(jid) or {}
                    orig_sum = orig.get("summary") if isinstance(orig.get("summary"), dict) else {}
                    entries = list(orig_sum.get("entries") or [])
                    entries.append({"text": entry_text})
                    summary = {
                        "kind": "group_note",
                        "noteId": orig_sum.get("noteId") or f"note-{n}",
                        "title": orig_sum.get("title") or "",
                        "format": orig_sum.get("format") or "",
                        "extra": orig_sum.get("extra") or "",
                        "entries": entries,
                    }
                else:
                    summary = {
                        "kind": "group_note",
                        "noteId": f"note-{n}",
                        "title": body.get("title") or "",
                        "format": body.get("format") or "",
                        "extra": body.get("extra") or "",
                        "entries": [{"text": entry_text}],
                    }
                self.messages[local_id] = {
                    "id": local_id,
                    "accountId": ACC,
                    "threadId": tid,
                    "serverId": server_id,
                    "type": 49,
                    "appMessageType": 53,
                    "senderId": self.self_wxid,
                    "direction": "outgoing",
                    "body": entry_text,
                    "summary": summary,
                }
                self.send_results[send_id] = {
                    "id": send_id,
                    "state": "accepted",
                    "serverId": server_id,
                    "serverMessageId": server_id,
                    "localMessageId": local_id,
                }
            return httpx.Response(202, json={"id": send_id, "state": "queued"})
        if rest[0] == "sends" and m == "GET":
            if self.send_state_override is not None:
                return httpx.Response(200, json={"id": rest[1], **self.send_state_override})
            if rest[1] in self.send_results:
                return httpx.Response(200, json=self.send_results[rest[1]])
            n = rest[1].removeprefix("send")
            return httpx.Response(200, json={"id": rest[1], "state": "accepted", "serverId": f"90{n}"})
        if rest[0] in ("jobs", "media-jobs"):
            jid = rest[1]
            if len(rest) == 3 and rest[2] == "retry" and m == "POST":
                body = json.loads(request.content) if request.content else {}
                self.media_batch_retries.append((jid, body))
                if jid in self.media_batch_retry_errors:
                    st, code = self.media_batch_retry_errors[jid]
                    return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
                if jid not in self.media_batch_jobs:
                    return httpx.Response(404, json={"error": {"code": "not_found", "retryable": False}})
                if jid in self.media_batch_retry_override:
                    self.media_batch_jobs[jid] = {"id": jid, "kind": "send_batch", **self.media_batch_retry_override[jid]}
                else:
                    cur = self.media_batch_jobs[jid]
                    res = cur.get("result") or {}
                    new_items = []
                    new_mids = []
                    any_needs_review = False
                    for it in res.get("items") or []:
                        item_copy = dict(it)
                        if item_copy.get("retryable") and item_copy.get("state") in ("failed", "cancelled"):
                            idx = int(item_copy.get("index", len(new_items)))
                            lid = f"local-retry-{jid}-{idx}"
                            sid = f"89{len(self.media_batch_retries)}{idx:02d}"
                            item_copy.update(
                                state="accepted",
                                serverMessageId=sid,
                                messageId=lid,
                                reason=None,
                                retryable=False,
                            )
                        elif item_copy.get("state") == "needs_review":
                            any_needs_review = True
                        if item_copy.get("messageId"):
                            new_mids.append(item_copy["messageId"])
                        new_items.append(item_copy)
                    self.media_batch_jobs[jid] = {
                        "id": jid,
                        "kind": "send_batch",
                        "state": "partial" if any_needs_review else "succeeded",
                        "result": {
                            "messageIds": new_mids,
                            "mediaGroup": res.get("mediaGroup"),
                            "items": new_items,
                        },
                    }
                return httpx.Response(202, json={"id": jid, "kind": "send_batch", "state": "queued"})
            if jid in self.media_batch_jobs:
                return httpx.Response(200, json=self.media_batch_jobs[jid])
            if jid in self.media_job_results:
                return httpx.Response(200, json=self.media_job_results[jid])
            if jid in self.transfer_jobs:
                return httpx.Response(200, json=self.transfer_jobs[jid])
            if jid.startswith("stjob"):
                n = jid.removeprefix("stjob")
                return httpx.Response(200, json={"id": jid, "state": "available", "kind": "sticker_send",
                                                 "serverMessageId": f"80{n}",
                                                 "result": {"serverAcceptance": "accepted",
                                                            "serverMessageId": f"80{n}",
                                                            "messageId": f"local-sticker-{n}"}})
            n = jid.removeprefix("job")
            return httpx.Response(200, json={"id": jid, "state": "accepted", "serverMessageId": f"80{n}",
                                             "result": {"messageIds": [f"local-media-{n}"]}})
        if rest[0] == "forwards" and len(rest) == 1 and m == "POST":
            err_spec = self.forward_error.pop(0) if isinstance(self.forward_error, list) and self.forward_error else (
                None if isinstance(self.forward_error, list) else self.forward_error
            )
            if err_spec:
                st, code = err_spec
                return httpx.Response(st, json={"error": {"code": code}})
            body = json.loads(request.content)
            key = request.headers["idempotency-key"]
            if key in self.forward_ops_by_key:
                return httpx.Response(202, json=self.forward_ops_by_key[key])
            self.forwards.append((body, key))
            n = len(self.forwards)
            op_id = f"fwdop{n}"
            mode = body.get("mode", "separate")
            mids = list(body.get("messageIds") or [])
            dest = body.get("destination", "")
            ov = (
                self.forward_op_override.pop(0)
                if isinstance(self.forward_op_override, list) and self.forward_op_override
                else (None if isinstance(self.forward_op_override, list) else self.forward_op_override)
            )
            if ov is not None:
                settled = {"id": op_id, "kind": "message_forward", **ov}
            else:
                items_out = []
                if mode == "combine":
                    items_out.append({
                        "index": 0,
                        "kind": "combined_record",
                        "sourceMessageIds": mids,
                        "state": "accepted",
                        "clientId": f"cli-{n}-0",
                        "serverId": f"9500{n}",
                        "localMessageId": f"local-comb-{n}",
                        "errorCode": None,
                    })
                else:
                    for idx, src_id in enumerate(mids):
                        items_out.append({
                            "index": idx,
                            "kind": "message",
                            "sourceMessageIds": [src_id],
                            "state": "accepted",
                            "clientId": f"cli-{n}-{idx}",
                            "serverId": f"9600{n}{idx}",
                            "localMessageId": f"local-fwd-{n}-{idx}",
                            "errorCode": None,
                        })
                if body.get("note"):
                    items_out.append({
                        "index": len(items_out),
                        "kind": "note",
                        "sourceMessageIds": [],
                        "state": "accepted",
                        "clientId": f"cli-{n}-note",
                        "serverId": f"9700{n}",
                        "localMessageId": f"local-note-{n}",
                        "errorCode": None,
                    })
                settled = {
                    "id": op_id,
                    "kind": "message_forward",
                    "state": "succeeded",
                    "result": {
                        "destination": dest,
                        "sourceThreadId": body.get("sourceThreadId"),
                        "mode": mode,
                        "messageIds": mids,
                        "partial": False,
                        "remoteOutcome": "accepted",
                        "profileProjection": "complete",
                        "items": items_out,
                    },
                }
            self.forward_ops[op_id] = settled
            self.forward_ops_by_key[key] = settled
            return httpx.Response(202, json={"id": op_id, "kind": "message_forward", "state": "queued"})
        if rest[:2] == ["forwards", "by-idempotency-key"] and m == "GET":
            key = request.url.params.get("key") or ""
            hit = self.forward_ops_by_key.get(key)
            if hit is None:
                return httpx.Response(404, json={"error": {"code": "forward_not_found"}})
            return httpx.Response(200, json=hit)
        if rest[0] == "operations" and len(rest) == 2 and rest[1] in self.forward_ops:
            return httpx.Response(200, json=self.forward_ops[rest[1]])
        if rest[0] == "events" and len(rest) == 1:
            if request.url.params.get("newest") == "true":
                return httpx.Response(200, json={"items": [{"cursor": "42"}], "nextCursor": "42"})
            after = int(request.url.params.get("after", "0"))
            if after < 42:
                return httpx.Response(200, json={"items": [{"cursor": "42"}], "nextCursor": "42"})
            return httpx.Response(200, json={"items": [], "nextCursor": "42"})
        if rest[:2] == ["events", "stream"]:
            return httpx.Response(200, text=self.sse_body, headers={"content-type": "text/event-stream"})
        if rest[0] == "consumers":
            return httpx.Response(200, json={})
        if rest == ["transfers"] and m == "GET":
            return httpx.Response(200, json={"items": []})
        if rest == ["contact-labels"] and m == "GET":
            return httpx.Response(200, json={"items": [], "refreshPending": False})
        if rest == ["moment-notices"] and m == "GET":
            return httpx.Response(200, json={"items": [], "next": None})
        if rest == ["moments", "status"] and m == "GET":
            return httpx.Response(200, json={"feed": None, "unreadNoticeCount": 0})
        if rest == ["moments", "read"] and m == "POST":
            return httpx.Response(200, json={"cleared": False, "upTo": None, "remoteSync": "not_needed"})
        raise AssertionError(f"unexpected {m} {path}")


class Sent:
    _next = 100

    def __init__(self, chat, text=None, file=None, kwargs=None):
        Sent._next += 1
        self.id = Sent._next
        self.chat, self.text, self.file, self.kwargs = chat, text, file, kwargs or {}
        # what Telethon exposes on the sent message (used to pair the bot's and your account's copies)
        self.message = text if text is not None else (self.kwargs.get("caption") or "")
        self.date = int(self.kwargs.get("date") or (1700000000 + self.id))
        self.media = None if file is None else types.MessageMediaDocument()
        self.via_bot_id = self.kwargs.get("via_bot_id")
        self.reply_markup = self.kwargs.get("reply_markup")
        self._media_uid = f"uid:fake-{self.id}" if file is not None else ""


class _FakeInlineQueryEvent:
    def __init__(self, bot, sender_id: int, text: str):
        from telethon.tl.custom import InlineBuilder

        self._bot = bot
        self.sender_id = sender_id
        self.text = text
        self.builder = InlineBuilder(bot)
        self.answered: list[dict] = []

    async def answer(self, results=None, cache_time=0, *, gallery=False, next_offset=None, private=False, **_kw):
        resolved = []
        for r in results or []:
            resolved.append(await r if asyncio.iscoroutine(r) else r)
        self.answered.append({
            "results": resolved,
            "cache_time": cache_time,
            "gallery": gallery,
            "next_offset": next_offset,
            "private": private,
        })
        return True


class _FakeInlineResult:
    def __init__(self, user, bot, result):
        self._user = user
        self._bot = bot
        self.result = result

    async def click(self, entity=None, reply_to=None, silent=False, **_kw):
        if self._user.inline_click_error is not None:
            err = self._user.inline_click_error
            if isinstance(err, list):
                if err:
                    raise err.pop(0)
            else:
                raise err
        sm = self.result.send_message
        is_photo = isinstance(self.result, types.InputBotInlineResultPhoto)
        uploaded_name = self._bot.uploaded_files[-1][1] if getattr(self._bot, "uploaded_files", None) else "contact-card.png"
        file_obj = SimpleNamespace(name=uploaded_name) if is_photo else None
        kw = {
            "reply_to": reply_to,
            "silent": silent,
            "via_bot_id": getattr(self._bot, "bot_id", 777),
            "reply_markup": getattr(sm, "reply_markup", None),
        }
        if is_photo:
            kw["caption"] = sm.message
            s = Sent(entity, file=file_obj, kwargs=kw)
        else:
            s = Sent(entity, text=sm.message, kwargs=kw)
        self._user.ops.append(("send_inline", s))
        if self._user.on_send:
            await self._user.on_send(s)
        self._user.sent.append(s)
        self._user.inline_sent.append(s)
        if getattr(self._bot, "inline_send_handler", None) is not None:
            upd = types.UpdateBotInlineSend(
                user_id=self._user.inline_sender_id,
                query=str(getattr(self.result, "id", "") or ""),
                id=str(getattr(self.result, "id", "") or ""),
                msg_id=types.InputBotInlineMessageID64(
                    dc_id=2,
                    owner_id=int(self._user.inline_sender_id or 1),
                    id=70000 + s.id,
                    access_hash=90000 + s.id,
                ),
            )
            await self._bot.inline_send_handler(upd)
        return s


class FakeBot:
    def __init__(self):
        self.bot_id = 777
        self.sent: list[Sent] = []
        self.edited: list[tuple[int, int, str, dict]] = []
        self.deleted: list[int] = []
        self.commands: list = []
        self.dead_chats: set[int] = set()
        self.invite_links: dict[int, str] = {}
        self.invite_errors: dict[int, Exception] = {}
        self.full_chat_calls: list[int] = []
        self.exported_invites: list[int] = []
        self.inline_handler = None
        self.inline_send_handler = None
        self.inline_events: list[_FakeInlineQueryEvent] = []
        self.inline_edits: list = []
        self.uploaded_files: list[tuple[bytes, str]] = []
        self.upload_media_peers: list = []
        self.upload_media_errors: list[Exception] = []
        self.album_returns_list: bool = False
        self.album_send_errors: list[Exception] = []

    @staticmethod
    def build_reply_markup(buttons):
        from telethon.client.buttons import ButtonMethods

        return ButtonMethods.build_reply_markup(buttons)

    async def _parse_message_text(self, message, parse_mode):
        from telethon.extensions import html as tg_html

        if parse_mode == "html":
            return tg_html.parse(message or "")
        return message or "", []

    async def get_input_entity(self, peer):
        if isinstance(peer, (types.InputPeerUser, types.InputPeerChat, types.InputPeerChannel, types.InputPeerSelf)):
            return peer
        pid = int(peer)
        if pid < -1000000000000:
            return types.InputPeerChannel(channel_id=abs(pid) - 10 ** 12, access_hash=0)
        if pid < 0:
            return types.InputPeerChat(chat_id=abs(pid))
        return types.InputPeerUser(user_id=pid, access_hash=0)

    async def upload_file(self, file, *, file_name=None, **_kw):
        raw = file.read() if hasattr(file, "read") else bytes(file)
        name = file_name or getattr(file, "name", None) or "upload.bin"
        self.uploaded_files.append((raw, name))
        return types.InputFile(id=len(self.uploaded_files), parts=1, name=name, md5_checksum="")

    async def __call__(self, request):
        if isinstance(request, functions.bots.SetBotCommandsRequest):
            self.commands.append((type(request.scope), [(c.command, c.description) for c in request.commands]))
            return True
        if isinstance(request, functions.messages.UploadMediaRequest):
            self.upload_media_peers.append(request.peer)
            if self.upload_media_errors:
                err = self.upload_media_errors.pop(0)
                if err is not None:
                    raise err
            pid = 9000 + len(self.upload_media_peers)
            return types.MessageMediaPhoto(
                photo=types.Photo(
                    id=pid,
                    access_hash=pid * 13,
                    file_reference=b"fake-ref",
                    date=0,
                    sizes=[],
                    dc_id=2,
                )
            )
        if isinstance(request, functions.messages.EditInlineBotMessageRequest):
            last_bytes = self.uploaded_files[-1][0] if self.uploaded_files else b""
            self.inline_edits.append({
                "id": request.id,
                "media": request.media,
                "message": request.message,
                "entities": request.entities,
                "reply_markup": request.reply_markup,
                "uploaded_bytes": last_bytes,
            })
            return True
        if isinstance(request, functions.messages.GetFullChatRequest):
            cid = -abs(int(request.chat_id))
            self.full_chat_calls.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = self.invite_links.get(cid)
            inv = types.ChatInviteExported(link=link, admin_id=1, date=None) if link else types.ChatInviteEmpty()
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=inv))
        if isinstance(request, functions.channels.GetFullChannelRequest):
            cid = -1000000000000 - int(request.channel.channel_id)
            self.full_chat_calls.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = self.invite_links.get(cid)
            inv = types.ChatInviteExported(link=link, admin_id=1, date=None) if link else types.ChatInviteEmpty()
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=inv))
        if isinstance(request, functions.messages.ExportChatInviteRequest):
            peer = request.peer
            cid = (
                -1000000000000 - int(peer.channel_id)
                if isinstance(peer, types.InputPeerChannel)
                else -abs(int(peer.chat_id))
            )
            self.exported_invites.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = f"https://t.me/+bot_{abs(cid)}_{len(self.exported_invites)}"
            self.invite_links[cid] = link
            return types.ChatInviteExported(link=link, admin_id=1, date=None)
        raise AssertionError(f"unexpected bot request {request}")

    async def send_message(self, chat, text, **kw):
        if chat in self.dead_chats:
            raise ValueError("Could not find the input entity")
        s = Sent(chat, text=text, kwargs=kw)
        self.sent.append(s)
        return s

    async def edit_message(self, chat, msg_id, text=None, **kw):
        self.edited.append((chat, msg_id, text, kw))
        for s in self.sent:
            if s.chat == chat and s.id == msg_id:
                if text is not None:
                    s.text = text
                    s.message = text
                if "file" in kw and kw["file"] is not None:
                    s.file = kw["file"]
                s.kwargs.update(kw)
                return s
        return Sent(chat, text=text, file=kw.get("file"), kwargs=kw)

    async def delete_messages(self, chat, ids):
        self.deleted.extend(ids)

    async def send_file(self, chat, file, **kw):
        if isinstance(file, (list, tuple)):
            if self.album_send_errors:
                raise self.album_send_errors.pop(0)
            if self.album_returns_list:
                caps = kw.get("caption")
                cap_list = list(caps) if isinstance(caps, (list, tuple)) else [caps]
                out = []
                for idx, item in enumerate(file):
                    item_kw = dict(kw)
                    item_kw["caption"] = cap_list[idx] if idx < len(cap_list) else ""
                    item_kw["_album_len"] = len(file)
                    item_kw["_album_idx"] = idx
                    s = Sent(chat, file=item, kwargs=item_kw)
                    self.sent.append(s)
                    out.append(s)
                return out
        s = Sent(chat, file=file, kwargs=kw)
        self.sent.append(s)
        return s


class FakeUser:
    def __init__(self):
        self.created: list[str] = []
        self.photos: list = []
        self.titles: list = []
        self.dialogs: list = []
        self.invited: list[int] = []
        self.sent: list[Sent] = []
        self.sent_msgs: list[tuple[int, str]] = []
        self.edited: list[tuple[int, int, str, dict]] = []
        self.deleted: list[int] = []
        self.ops: list[tuple[str, object]] = []
        self.on_invite = None
        self.on_send = None
        self.invite_links: dict[int, str] = {}
        self.invite_errors: dict[int, Exception] = {}
        self.full_chat_calls: list[int] = []
        self.exported_invites: list[int] = []
        self.inline_bot: FakeBot | None = None
        self.inline_sender_id: int = 999
        self.inline_error: Exception | None = None
        self.inline_click_error: Exception | None = None
        self.inline_queries: list[tuple[object, str, object]] = []
        self.inline_sent: list[Sent] = []
        self.service_msg_ids: list[int] = []
        self._next_service_id: int = 800000
        self.edit_title_error: Exception | None = None

    def _service_update(self, peer, action, *, channel: bool = False):
        self._next_service_id += 1
        sid = self._next_service_id
        self.service_msg_ids.append(sid)
        msg = types.MessageService(id=sid, peer_id=peer, date=None, action=action)
        upd = (
            types.UpdateNewChannelMessage(message=msg, pts=1, pts_count=1)
            if channel else types.UpdateNewMessage(message=msg, pts=1, pts_count=1)
        )
        return types.Updates(updates=[upd], users=[], chats=[], date=None, seq=0)

    async def inline_query(self, bot, query, *, entity=None, offset=None, geo_point=None):
        self.inline_queries.append((bot, query, entity))
        if self.inline_error is not None:
            raise self.inline_error
        if self.inline_bot is None or self.inline_bot.inline_handler is None:
            return []
        ev = _FakeInlineQueryEvent(self.inline_bot, self.inline_sender_id, query)
        self.inline_bot.inline_events.append(ev)
        await self.inline_bot.inline_handler(ev)
        if not ev.answered:
            return []
        return [_FakeInlineResult(self, self.inline_bot, r) for r in ev.answered[-1]["results"]]

    async def get_input_entity(self, chat):
        chat = int(chat)
        if chat < -1000000000000:
            return types.InputPeerChannel(channel_id=abs(chat) - 10 ** 12, access_hash=0)
        return types.InputPeerChat(chat_id=abs(chat))

    async def iter_dialogs(self, limit=80):
        for d in self.dialogs[:limit]:
            yield d

    async def send_message(self, chat, text, **kw):
        self.sent_msgs.append((chat, text))
        s = Sent(chat, text=text, kwargs=kw)
        self.ops.append(("send_message", s))
        if self.on_send:
            await self.on_send(s)
        self.sent.append(s)
        return s

    async def send_file(self, chat, file, **kw):
        s = Sent(chat, file=file, kwargs=kw)
        self.ops.append(("send_file", s))
        if self.on_send:
            await self.on_send(s)
        self.sent.append(s)
        return s

    async def edit_message(self, chat, msg_id, text=None, **kw):
        self.edited.append((chat, msg_id, text, kw))
        for s in self.sent:
            if s.chat == chat and s.id == msg_id:
                if text is not None:
                    s.text = text
                    s.message = text
                if "file" in kw and kw["file"] is not None:
                    s.file = kw["file"]
                s.kwargs.update(kw)
                return s
        return Sent(chat, text=text, file=kw.get("file"), kwargs=kw)

    async def delete_messages(self, chat, ids):
        self.deleted.extend(ids)
        self.ops.append(("delete_messages", list(ids)))

    async def __call__(self, request):
        if isinstance(request, functions.messages.CreateChatRequest):
            self.created.append(request.title)
            chat = types.Chat(id=500 + len(self.created), title=request.title, photo=types.ChatPhotoEmpty(),
                              participants_count=2, date=None, version=1)
            self._next_service_id += 1
            sid = self._next_service_id
            self.service_msg_ids.append(sid)
            created = types.MessageService(
                id=sid,
                peer_id=types.PeerChat(chat.id),
                date=None,
                action=types.MessageActionChatCreate(title=request.title, users=[]),
            )
            return types.messages.InvitedUsers(
                updates=types.Updates(
                    updates=[types.UpdateNewMessage(message=created, pts=1, pts_count=1)],
                    users=[], chats=[chat], date=None, seq=0,
                ),
                missing_invitees=[],
            )
        if isinstance(request, functions.messages.EditChatPhotoRequest):
            self.photos.append((request.chat_id, request.photo.file[1]))
            return self._service_update(
                types.PeerChat(request.chat_id),
                types.MessageActionChatEditPhoto(photo=types.PhotoEmpty(id=self._next_service_id + 1)),
            )
        if isinstance(request, functions.channels.EditPhotoRequest):
            cid = request.channel.channel_id
            self.photos.append((cid, request.photo.file[1]))
            return self._service_update(
                types.PeerChannel(cid),
                types.MessageActionChatEditPhoto(photo=types.PhotoEmpty(id=self._next_service_id + 1)),
                channel=True,
            )
        if isinstance(request, functions.messages.EditChatTitleRequest):
            if self.edit_title_error is not None:
                raise self.edit_title_error
            self.titles.append((request.chat_id, request.title))
            return self._service_update(
                types.PeerChat(request.chat_id),
                types.MessageActionChatEditTitle(title=request.title),
            )
        if isinstance(request, functions.channels.EditTitleRequest):
            if self.edit_title_error is not None:
                raise self.edit_title_error
            cid = request.channel.channel_id
            self.titles.append((cid, request.title))
            return self._service_update(
                types.PeerChannel(cid),
                types.MessageActionChatEditTitle(title=request.title),
                channel=True,
            )
        if isinstance(request, functions.messages.AddChatUserRequest):
            self.invited.append(-request.chat_id)
            if self.on_invite:
                self.on_invite(-request.chat_id)
            return None
        if isinstance(request, functions.channels.InviteToChannelRequest):
            self.invited.append(request.channel)
            if self.on_invite:
                self.on_invite(request.channel)
            return None
        if isinstance(request, functions.messages.GetFullChatRequest):
            cid = -abs(int(request.chat_id))
            self.full_chat_calls.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = self.invite_links.get(cid)
            inv = types.ChatInviteExported(link=link, admin_id=1, date=None) if link else types.ChatInviteEmpty()
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=inv))
        if isinstance(request, functions.channels.GetFullChannelRequest):
            cid = -1000000000000 - int(request.channel.channel_id)
            self.full_chat_calls.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = self.invite_links.get(cid)
            inv = types.ChatInviteExported(link=link, admin_id=1, date=None) if link else types.ChatInviteEmpty()
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=inv))
        if isinstance(request, functions.messages.ExportChatInviteRequest):
            peer = request.peer
            cid = (
                -1000000000000 - int(peer.channel_id)
                if isinstance(peer, types.InputPeerChannel)
                else -abs(int(peer.chat_id))
            )
            self.exported_invites.append(cid)
            if err := self.invite_errors.get(cid):
                raise err
            link = f"https://t.me/+inv_{abs(cid)}_{len(self.exported_invites)}"
            self.invite_links[cid] = link
            return types.ChatInviteExported(link=link, admin_id=1, date=None)
        raise AssertionError(f"unexpected request {request}")


def tg_event(chat_id, msg_id, text, reply_to=None, *, date=None, fwd_from=None, media=None, media_uid="", entities=None,
             via_bot_id=None, quote_text=None, quote_offset=None, reply_to_text=None, get_reply_message=None):
    reply_obj = (
        SimpleNamespace(
            reply_to_msg_id=reply_to,
            quote=bool(quote_text),
            quote_text=quote_text,
            quote_offset=quote_offset,
        )
        if reply_to else None
    )
    msg = SimpleNamespace(
        id=msg_id,
        message=text,
        date=date,
        fwd_from=fwd_from,
        action=None,
        via_bot_id=via_bot_id,
        media=media,
        entities=entities or [],
        _media_uid=media_uid,
        _reply_to_text=reply_to_text,
        reply_to=reply_obj,
    )
    if get_reply_message is not None:
        msg.get_reply_message = get_reply_message
    return SimpleNamespace(message=msg, chat_id=chat_id)


FORUM = -1009000000001
OWNER = 4242


class FakeForumBot(FakeBot):
    """The bot as admin of a forum supergroup (or standalone group): creates/edits topics and group info."""

    def __init__(self):
        super().__init__()
        self.topics: dict[int, tuple[str, int]] = {}  # topic id -> (title, icon colour)
        self.topic_edits: list[tuple[int, str]] = []
        self.group_titles: dict[int, str] = {}
        self.title_edits: list[tuple[int, str]] = []
        self.photo_edits: list[tuple[int, bytes]] = []
        self.deleted_topics: set[int] = set()
        self.next_topic = 10 ** 6  # far from Sent ids
        self.service_msg_ids: list[int] = []
        self._next_service_id: int = 900000

    def _service_update(self, peer, action, *, channel: bool = False):
        self._next_service_id += 1
        sid = self._next_service_id
        self.service_msg_ids.append(sid)
        msg = types.MessageService(id=sid, peer_id=peer, date=None, action=action)
        upd = (
            types.UpdateNewChannelMessage(message=msg, pts=1, pts_count=1)
            if channel else types.UpdateNewMessage(message=msg, pts=1, pts_count=1)
        )
        return types.Updates(updates=[upd], users=[], chats=[], date=None, seq=0)

    async def get_input_entity(self, chat):
        return types.InputPeerChannel(channel_id=abs(chat) - 10 ** 12, access_hash=0)

    async def upload_file(self, f, file_name=None):
        return ("uploaded", f.read())

    async def __call__(self, request):
        if isinstance(request, functions.messages.CreateForumTopicRequest):
            self.next_topic += 10
            tid = self.next_topic
            self.topics[tid] = (request.title, request.icon_color)
            created = types.MessageService(
                id=tid, peer_id=types.PeerChannel(9000000001),
                action=types.MessageActionTopicCreate(title=request.title, icon_color=request.icon_color))
            return types.Updates(updates=[types.UpdateMessageID(id=tid, random_id=1),
                                          types.UpdateNewChannelMessage(message=created, pts=1, pts_count=1)],
                                 users=[], chats=[], date=None, seq=0)
        if isinstance(request, functions.messages.EditForumTopicRequest):
            if self.topics.get(request.topic_id, ("",))[0] == request.title:
                raise errors.BadRequestError(request=None, message="TOPIC_NOT_MODIFIED")
            self.topic_edits.append((request.topic_id, request.title))
            self.topics[request.topic_id] = (request.title, self.topics[request.topic_id][1])
            peer_id = types.PeerChannel(request.peer.channel_id) if isinstance(request.peer, types.InputPeerChannel) else None
            return self._service_update(peer_id, types.MessageActionTopicEdit(title=request.title), channel=True)
        if isinstance(request, functions.messages.EditChatTitleRequest):
            if self.group_titles.get(request.chat_id) == request.title:
                raise errors.ChatNotModifiedError(request=None)
            self.group_titles[request.chat_id] = request.title
            self.title_edits.append((request.chat_id, request.title))
            return self._service_update(
                types.PeerChat(request.chat_id),
                types.MessageActionChatEditTitle(title=request.title),
            )
        if isinstance(request, functions.channels.EditTitleRequest):
            cid = request.channel.channel_id
            if self.group_titles.get(cid) == request.title:
                raise errors.ChatNotModifiedError(request=None)
            self.group_titles[cid] = request.title
            self.title_edits.append((cid, request.title))
            return self._service_update(
                types.PeerChannel(cid),
                types.MessageActionChatEditTitle(title=request.title),
                channel=True,
            )
        if isinstance(request, functions.messages.EditChatPhotoRequest):
            self.photo_edits.append((request.chat_id, request.photo.file[1]))
            return self._service_update(
                types.PeerChat(request.chat_id),
                types.MessageActionChatEditPhoto(photo=types.PhotoEmpty(id=self._next_service_id + 1)),
            )
        if isinstance(request, functions.channels.EditPhotoRequest):
            cid = request.channel.channel_id
            self.photo_edits.append((cid, request.photo.file[1]))
            return self._service_update(
                types.PeerChannel(cid),
                types.MessageActionChatEditPhoto(photo=types.PhotoEmpty(id=self._next_service_id + 1)),
                channel=True,
            )
        return await super().__call__(request)

    async def send_message(self, chat, text, **kw):
        if kw.get("reply_to") in self.deleted_topics:
            raise errors.TopicDeletedError(request=None)
        return await super().send_message(chat, text, **kw)


def forum_event(chat_id, msg_id, text, topic=None, reply_to=None, *, is_forum=True):
    """A message of yours in a forum group, as the bot sees it. topic=None: the General topic."""
    if topic is None:
        rt = SimpleNamespace(reply_to_msg_id=reply_to, reply_to_top_id=None, forum_topic=False) if reply_to else None
    elif reply_to:
        rt = SimpleNamespace(forum_topic=True, reply_to_msg_id=reply_to, reply_to_top_id=topic)
    else:
        rt = SimpleNamespace(forum_topic=True, reply_to_msg_id=topic, reply_to_top_id=None)
    msg = SimpleNamespace(id=msg_id, message=text, action=None, via_bot_id=None, media=None, reply_to=rt)

    async def get_chat():
        return SimpleNamespace(forum=is_forum, title="WeChat")
    return SimpleNamespace(message=msg, chat_id=chat_id, sender_id=OWNER, get_chat=get_chat)


OA_FORUM = -1009000000002


class LoginDaemon:
    """agent-wechat with no account yet; QR login goes awaiting_scan(1) -> awaiting_scan(2) -> succeeded."""

    def __init__(self):
        self.accounts: list[dict] = []
        self.authenticated = False
        self.ops = [{"state": "awaiting_scan", "result": {"qrGeneration": 1, "qrAvailable": True}},
                    {"state": "awaiting_scan", "result": {"qrGeneration": 1, "qrAvailable": True}},
                    {"state": "awaiting_scan", "result": {"qrGeneration": 2, "qrAvailable": True}},
                    {"state": "awaiting_approval", "result": {}},
                    {"state": "succeeded", "result": {}}]
        self.ops_by_strategy: dict[str, list[dict]] = {}
        self.login_strategies: list[str] = []
        self.cancelled_ops: list[str] = []
        self.qr_fetches: list[str] = []
        self.connected = False
        self.account_infos: list[dict] = []  # optional scripted responses for GET accounts/{ACC}
        self.login_errors: list[tuple[int, str]] = []  # optional scripted errors for POST auth/login
        self.connect_errors: list[tuple[int, str]] = []  # optional scripted errors for POST connect
        self.self_wxid: str = "wxid_login_self"
        self.profile_requests: list[dict[str, str]] = []
        self.profile_error: tuple[int, str] | Exception | None = None
        self.own_profile_override: dict | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        m = request.method
        if path == "accounts" and m == "GET":
            return httpx.Response(200, json={"items": self.accounts})
        if path == "accounts" and m == "POST":
            self.accounts.append({"id": ACC, "alias": json.loads(request.content)["alias"]})
            return httpx.Response(201, json=self.accounts[-1])
        if path == f"accounts/{ACC}":
            if self.account_infos:
                info = self.account_infos.pop(0) if len(self.account_infos) > 1 else self.account_infos[0]
                return httpx.Response(200, json={"id": ACC, **info})
            conn = "online" if self.connected else "disconnected"
            return httpx.Response(200, json={"id": ACC, "authenticated": self.authenticated, "connection": conn})
        if path == f"accounts/{ACC}/connect":
            if self.connect_errors:
                st, code = self.connect_errors.pop(0)
                return httpx.Response(st, json={"error": {"code": code}})
            self.connected = True
            return httpx.Response(200, json={})
        if path == f"accounts/{ACC}/auth/login":
            assert request.headers["idempotency-key"]
            if self.login_errors:
                st, code = self.login_errors.pop(0)
                return httpx.Response(st, json={"error": {"code": code}})
            strategy = json.loads(request.content).get("strategy", "auto")
            self.login_strategies.append(strategy)
            if strategy in self.ops_by_strategy:
                self.ops = list(self.ops_by_strategy[strategy])
            return httpx.Response(202, json={"id": "op1", "kind": "login", **self.ops[0]})
        if path == f"accounts/{ACC}/operations/op1" and m == "DELETE":
            self.cancelled_ops.append("op1")
            return httpx.Response(200, json={})
        if path == f"accounts/{ACC}/operations/op1":
            if len(self.ops) > 1:
                self.ops.pop(0)
            if self.ops[0]["state"] == "succeeded":
                self.authenticated = True
            return httpx.Response(200, json={"id": "op1", **self.ops[0]})
        if path == f"accounts/{ACC}/operations/op1/qr":
            self.qr_fetches.append(request.url.params.get("generation"))
            return httpx.Response(200, content=b"\x89PNG-qr", headers={"content-type": "image/png"})
        if path == f"accounts/{ACC}/profile" and m == "GET":
            self.profile_requests.append(dict(request.url.params))
            if isinstance(self.profile_error, Exception):
                raise self.profile_error
            if isinstance(self.profile_error, tuple):
                st, code = self.profile_error
                return httpx.Response(st, json={"error": {"code": code, "retryable": st >= 500}})
            payload = {
                "accountId": ACC,
                "username": self.self_wxid,
                "alias": "login_self",
                "nickname": "Login Self",
                "gender": "unspecified",
                "region": {"country": "", "province": "", "city": ""},
                "signature": "",
                "patSuffix": "",
                "patSuffixVersion": 0,
                "avatarAvailable": False,
                "avatarRevision": None,
                "cover": {"available": False, "objectId": None, "offset": 0, "revision": None},
                "syncedAt": "2026-12-16T22:18:57Z",
            }
            if isinstance(self.own_profile_override, dict):
                payload.update(self.own_profile_override)
            return httpx.Response(200, json=payload)
        if path == f"accounts/{ACC}/contact-requests" and m == "GET":
            return httpx.Response(200, json={"items": [], "pendingIncomingCount": 0})
        if path == f"accounts/{ACC}/transfers" and m == "GET":
            return httpx.Response(200, json={"items": []})
        raise AssertionError(f"unexpected {m} {path}")


class _FakeCallsSocket:
    def __init__(self):
        self.closed = False
        self.commands: list[dict] = []
        self.responses: list[dict] = []
        self.on_command = None

    async def command(self, payload: dict, timeout: float = 10.0) -> dict:
        self.commands.append(payload)
        if self.on_command:
            resp = await self.on_command(payload)
            if resp is not None:
                return resp
        if self.responses:
            return self.responses.pop(0)
        return {"type": "command.result", "requestId": payload.get("requestId", "r1"), "status": "accepted"}

    async def close(self) -> None:
        self.closed = True


class _CallbackEvent:
    def __init__(self, sender_id: int, data: bytes, chat_id: int | None = None, msg_id: int | None = None,
                 *, msg=None):
        self.sender_id = sender_id
        self.chat_id = sender_id if chat_id is None else chat_id
        self.msg_id = msg_id
        self.message_id = msg_id
        self.data = data
        self._msg = msg
        self.answers: list[tuple[str | None, bool]] = []
        self.edits: list[tuple[str | None, dict]] = []

    async def get_message(self):
        return self._msg

    async def answer(self, message: str | None = None, *, alert: bool = False) -> None:
        self.answers.append((message, alert))

    async def edit(self, text: str | None = None, **kw) -> None:
        self.edits.append((text, kw))


class _FakeMediaSocket:
    """Stands in for the agent-wechat media socket of one call."""

    def __init__(self):
        self.sent: list[dict] = []
        self.sent_bytes: list[bytes] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_json(self, obj: dict) -> None:
        self.sent.append(obj)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def events(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(None)


def _init_data(bot_token: str, user_id: int, auth_date: int | None = None) -> str:
    import hashlib
    import hmac
    import time
    from urllib.parse import urlencode
    fields = {"auth_date": str(auth_date or int(time.time())), "query_id": "AAE",
              "user": json.dumps({"id": user_id, "first_name": "Me"}, separators=(",", ":"))}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def _button_urls(sent) -> list[str]:
    urls = [getattr(getattr(b, "type", None), "url", None) or getattr(b, "url", None)
            for row in (sent.kwargs.get("buttons") or []) for b in row]
    return [u for u in urls if u]


def _button_texts(sent) -> list[str]:
    return [b.text for row in (sent.kwargs.get("buttons") or []) for b in row]


class _AiohttpDrainResetProbe:
    """Trigger aiohttp's real `BaseProtocol.connection_lost(ConnectionResetError)` during server `StreamWriter.drain()`
    (or before `StreamResponse.prepare()` when `on_prepare=True`), producing aiohttp's real `ConnectionError` /
    `ClientConnectionResetError`, and collect any `aiohttp.server` ERROR log records."""

    def __init__(self, *, on_prepare: bool = False) -> None:
        self.on_prepare = on_prepare
        self.triggered = 0
        self.server_errors: list[object] = []
        self._handler = None
        self._patcher = None

    def __enter__(self) -> _AiohttpDrainResetProbe:
        import logging
        from unittest.mock import patch

        from aiohttp import http_writer, web, web_protocol

        probe = self

        class _ErrCollector(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.levelno >= logging.ERROR:
                    probe.server_errors.append(record)

        self._handler = _ErrCollector()
        logging.getLogger("aiohttp.server").addHandler(self._handler)

        if self.on_prepare:
            orig_prepare = web.StreamResponse.prepare

            async def _sim_prepare(resp, request):
                proto = request._protocol
                if isinstance(proto, web_protocol.RequestHandler) and proto.transport is not None:
                    probe.triggered += 1
                    tr = proto.transport
                    proto.connection_lost(ConnectionResetError(104, "Connection reset by peer"))
                    tr.close()
                return await orig_prepare(resp, request)

            self._patcher = patch.object(web.StreamResponse, "prepare", _sim_prepare)
        else:
            orig_drain = http_writer.StreamWriter.drain

            async def _sim_drain(writer):
                proto = writer._protocol
                if isinstance(proto, web_protocol.RequestHandler) and proto.transport is not None:
                    probe.triggered += 1
                    tr = proto.transport
                    if not proto._paused:
                        proto.pause_writing()
                    loop = asyncio.get_running_loop()

                    def _reset() -> None:
                        proto.connection_lost(ConnectionResetError(104, "Connection reset by peer"))
                        tr.close()

                    loop.call_soon(_reset)
                    await proto._drain_helper()
                    return
                await orig_drain(writer)

            self._patcher = patch.object(http_writer.StreamWriter, "drain", _sim_drain)

        self._patcher.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        import logging

        if self._patcher is not None:
            self._patcher.stop()
            self._patcher = None
        if self._handler is not None:
            logging.getLogger("aiohttp.server").removeHandler(self._handler)
            self._handler = None


class BridgeTestMixin:
    """Shared Bridge + FakeDaemon + FakeUser + FakeBot fixture for bridge tests."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                     BridgeConfig(), Path(self.tmp.name) / "config.toml")
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        from bridge.geocoding import ReverseGeocoder
        self.b._geocoder = ReverseGeocoder(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def event(self, mid, tid, origin="live", direction="incoming"):
        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": tid, "origin": origin,
                                            "direction": direction}})
