"""Minimal async client for the agent-wechat daemon HTTP API (/v1)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import struct
import tempfile
import time
import uuid
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import quote, unquote, urlsplit

import httpx

log = logging.getLogger("wechat")

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_FRAME = 4 * 1024 * 1024
_WS_IDLE_PING_SECONDS = 45.0
_WS_PONG_TIMEOUT_SECONDS = 15.0
_WS_MAX_QUEUED_MEDIA_FRAMES = 256
_NO_EARLY_RETURN = object()

# Calls Protocol v3 and v4 (adds call.clear_video).
CALL_PROTOCOL_VERSIONS = (3, 4)


_CHINA_TZ = timezone(timedelta(hours=8))


def _parse_msg_ts(val: Any) -> int:
    """Parse a WeChat message timestamp (Unix s/ms or ISO-8601 string) to Unix seconds, or 0."""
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
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CHINA_TZ)
        return int(dt.timestamp())
    return 0


WXCM_MAGIC = b"WXCM"
WXCM_VERSION = 3  # binary WXCM framing version (stays 3 across JSON protocol v3 and v4)
WXCM_HEADER_STRUCT = struct.Struct("!4sBBHIIQQI")  # 36-byte big-endian header
WXCM_KIND_PCM_S16LE = 1
WXCM_KIND_H265 = 2
WXCM_KIND_H264 = 3
WXCM_KIND_JPEG = 4
WXCM_MAX_AUDIO_PAYLOAD = 64 * 1024
WXCM_MAX_VIDEO_PAYLOAD = 512 * 1024
_WXCM_VIDEO_KINDS = (WXCM_KIND_H265, WXCM_KIND_H264, WXCM_KIND_JPEG)
_WXCM_KNOWN_VIDEO_FLAGS = 0x000F


def encode_wxcm_frame(track_id: int, generation: int, payload: bytes, *,
                      kind: int = WXCM_KIND_PCM_S16LE, flags: int = 0,
                      sequence: int = 0, timestamp_micros: int = 0) -> bytes:
    """Pack a binary WXCM v3 media frame (36-byte big-endian header + raw payload)."""
    if track_id <= 0 or generation <= 0:
        raise ValueError("WXCM track_id and generation must be positive")
    if not payload:
        raise ValueError("WXCM payload must not be empty")
    if kind == WXCM_KIND_PCM_S16LE:
        if flags != 0:
            raise ValueError("WXCM PCM frames must have flags == 0")
        if len(payload) > WXCM_MAX_AUDIO_PAYLOAD:
            raise ValueError("WXCM PCM payload exceeds limit")
    elif kind in _WXCM_VIDEO_KINDS:
        if flags & ~_WXCM_KNOWN_VIDEO_FLAGS:
            raise ValueError("WXCM video frame has unknown flag bits")
        if len(payload) > WXCM_MAX_VIDEO_PAYLOAD:
            raise ValueError("WXCM video payload exceeds limit")
    else:
        raise ValueError(f"Unsupported WXCM payload kind: {kind}")
    header = WXCM_HEADER_STRUCT.pack(
        WXCM_MAGIC, WXCM_VERSION, kind, flags,
        track_id, generation, sequence, timestamp_micros, len(payload),
    )
    return header + payload


def decode_wxcm_frame(data: bytes) -> dict | None:
    """Parse and validate a binary WXCM v3 media frame, returning None if malformed."""
    if len(data) <= WXCM_HEADER_STRUCT.size:
        return None
    magic, version, kind, flags, track_id, generation, sequence, ts_micros, payload_len = (
        WXCM_HEADER_STRUCT.unpack_from(data, 0)
    )
    if magic != WXCM_MAGIC or version != WXCM_VERSION or track_id == 0 or generation == 0:
        return None
    payload = data[WXCM_HEADER_STRUCT.size:]
    if payload_len == 0 or payload_len != len(payload):
        return None
    if kind == WXCM_KIND_PCM_S16LE:
        if flags != 0 or payload_len > WXCM_MAX_AUDIO_PAYLOAD:
            return None
    elif kind in _WXCM_VIDEO_KINDS:
        if (flags & ~_WXCM_KNOWN_VIDEO_FLAGS) or payload_len > WXCM_MAX_VIDEO_PAYLOAD:
            return None
    else:
        return None
    return {
        "kind": kind,
        "flags": flags,
        "trackId": track_id,
        "generation": generation,
        "sequence": sequence,
        "timestampMicros": ts_micros,
        "payload": payload,
    }

# WeChat numeric message types (NativeMessage.type)
TEXT, IMAGE, VOICE, VIDEO, STICKER, LOCATION, APP, CALL_RECORD, SHORT_VIDEO, SYSTEM, SYSMSG = (
    1, 3, 34, 43, 47, 48, 49, 50, 62, 10000, 10002,
)
SYSTEM_TYPES = (SYSTEM, SYSMSG)
CONTACT_CARD, WECOM_CARD, KEFU_CARD = 42, 66, 67
CONTACT_CARD_TYPES = (CONTACT_CARD, WECOM_CARD, KEFU_CARD)
APP_FILE, APP_SHARED_STICKER, APP_FORWARDED, APP_BIG_XML = 6, 8, 19, 40
APP_CHANNELS_CARD, APP_CHANNELS, APP_GROUP_NOTE, APP_QUOTE, APP_PAT = 50, 51, 53, 57, 62
APP_UPLOAD_NOTICE, APP_FILE_VARIANT, APP_UPLOAD_NOTICE_VARIANT = 74, 130, 131
APP_FILE_TYPES = (APP_FILE, APP_FILE_VARIANT)
APP_UPLOAD_NOTICE_TYPES = (APP_UPLOAD_NOTICE, APP_UPLOAD_NOTICE_VARIANT)
FORWARDABLE_APP_SUBTYPES = frozenset({
    1, 3, 4, 5, 6, 8, 19, 24, 33, 36, 50, 51, 53, 57, 63, 68, 82, 87, 92, 93,
    101, 105, 111, 130, 132, 135, 139,
})
# Official WeChat message translation target language codes (agent-wechat >= 4.15.0 #1441)
TRANSLATION_LANGUAGES = (
    "zh_CN", "zh_TW", "zh_HK", "en", "id", "ms", "es", "ko", "it",
    "ja", "pt", "ru", "th", "vi", "ar", "tr", "de", "fr",
)


def is_sticker_message(msg: dict | None) -> bool:
    """True for ordinary WeChat stickers (type 47) and shared app stickers (49/8)."""
    if not isinstance(msg, dict):
        return False
    t = msg.get("type")
    return t == STICKER or (t == APP and msg.get("appMessageType") == APP_SHARED_STICKER)


def is_pat_message(msg: dict | None) -> bool:
    """True for WeChat pat (拍一拍) messages (49/62 or summary.kind == 'pat')."""
    if not isinstance(msg, dict):
        return False
    if msg.get("type") == APP and msg.get("appMessageType") == APP_PAT:
        return True
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("kind") == "pat"


def is_group_note_message(msg: dict | None) -> bool:
    """True for WeChat Group Note (群接龙) messages (49/53 or summary.kind == 'group_note')."""
    if not isinstance(msg, dict):
        return False
    if msg.get("type") == APP and msg.get("appMessageType") == APP_GROUP_NOTE:
        return True
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("kind") == "group_note"


def is_transfer_message(msg: dict | None) -> bool:
    """True when `msg` carries a structured WeChat Transfer summary (type 49, subtype 2000)."""
    if not isinstance(msg, dict):
        return False
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("kind") == "transfer"


def is_red_packet_message(msg: dict | None) -> bool:
    """True when `msg` carries a structured WeChat Red Packet summary (type 49, subtype 2001)."""
    if not isinstance(msg, dict):
        return False
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("kind") == "red_packet"


def is_ordinary_red_packet(msg: dict | None) -> bool:
    """True when `msg` is an ordinary (non-WeCom) WeChat Red Packet (`scene == 'ordinary'`, `sceneid=1002`)."""
    if not is_red_packet_message(msg):
        return False
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("scene") == "ordinary"


def is_call_record_message(msg: dict | None) -> bool:
    """True for WeChat 1-on-1 voice/video call records (type 50 or summary.kind == 'call', v4.4.0 #1160)."""
    if not isinstance(msg, dict):
        return False
    if msg.get("type") == CALL_RECORD:
        return True
    summary = msg.get("summary")
    return isinstance(summary, dict) and summary.get("kind") == "call"


def can_forward_message(msg: dict | None) -> bool:
    """True when `agent-wechat >= 3.9.0` supports forwarding a stored message (`POST /forwards`)."""
    if not isinstance(msg, dict) or msg.get("recall"):
        return False
    t = msg.get("type")
    if not isinstance(t, int) or t >= SYSTEM:
        return False
    if t in (VOICE, 35, CALL_RECORD, WECOM_CARD):
        return False
    if t in (CONTACT_CARD, KEFU_CARD):
        summary = msg.get("summary")
        if isinstance(summary, dict) and summary.get("kind") == "contact_card" and summary.get("cardKind") == "wecom":
            return False
        return True
    if t in (TEXT, IMAGE, VIDEO, STICKER, LOCATION):
        return True
    if t == APP:
        sub = msg.get("appMessageType")
        return isinstance(sub, int) and sub in FORWARDABLE_APP_SUBTYPES
    return False


def can_combine_message(msg: dict | None) -> bool:
    """True when `msg` can be included in a combine-and-forward (`49/19`) record."""
    if not can_forward_message(msg):
        return False
    # Contact cards (42 personal/OA, 67 customer support) can be forwarded one-by-one, never combined.
    return msg.get("type") not in (CONTACT_CARD, KEFU_CARD)


def is_wecom_group_id(wx_id: str | None) -> bool:
    """True for Enterprise WeChat (WeCom) external group IDs (`…@im.chatroom`)."""
    return bool(wx_id) and wx_id.endswith("@im.chatroom")


def is_group_id(wx_id: str | None) -> bool:
    """True for both ordinary WeChat groups (`@chatroom`) and WeCom external groups (`@im.chatroom`)."""
    return bool(wx_id) and wx_id.endswith(("@chatroom", "@im.chatroom"))


_MAX_TYPING_THREAD_ID_BYTES = 256
_TYPING_SYSTEM_PEERS = frozenset({
    "filehelper",
    "weixin",
    "weibo",
    "fmessage",
    "floatbottle",
    "medianote",
    "qmessage",
    "tmessage",
    "masssendapp",
    "newsapp",
    "blogapp",
    "qqmail",
    "qqsync",
    "lbsapp",
    "shakeapp",
    "brandsessionholder",
    "brandservicesessionholder",
    "appbrandcustomerservicemsg",
    "service_officialaccounts",
    "notifymessage",
    "notification_messages",
    "wa_app_kefu_message",
    "wxzhifu",
})
_TYPING_TIMEOUT = httpx.Timeout(5.0, connect=3.0)


def is_typing_supported_thread(thread_id: str | None, own_username: str | None = None) -> bool:
    """True when `thread_id` is a 1:1 personal WeChat chat that supports typing indicators (agent-wechat >= 4.8.0)."""
    if not thread_id or len(thread_id.encode("utf-8", errors="ignore")) > _MAX_TYPING_THREAD_ID_BYTES:
        return False
    if own_username and thread_id == own_username:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in thread_id):
        return False
    if "@" in thread_id or thread_id.startswith("gh_"):
        return False
    return thread_id not in _TYPING_SYSTEM_PEERS

SEND_DONE = {"accepted", "completed", "succeeded", "available", "failed", "needs_review", "cancelled"}
SEND_OK = {"accepted", "completed", "succeeded", "available"}
JOB_DONE = {"accepted", "completed", "succeeded", "available", "failed", "partial", "cancelled",
            "expired", "needs_review", "unsupported"}
MEDIA_BATCH_MIN_ITEMS = 2
MEDIA_BATCH_SET_MIN_ITEMS = 3
MEDIA_BATCH_MAX_ITEMS = 99
# Send kinds that support `quote` on `POST /sends` (agent-wechat >= 4.9.0; plain files are refused).
QUOTED_MEDIA_SEND_KINDS = frozenset({"image", "video", "voice", "sticker", "media_batch"})
# Send kinds that support `quote.partial` (agent-wechat >= 4.14.0; voice replies reject `partial`).
PARTIAL_QUOTE_SEND_KINDS = frozenset({"text", "image", "video", "sticker", "media_batch"})
# Partial-text quote errors (agent-wechat >= 4.14.0, #1368); retry whole-message quote before plain fallback.
PARTIAL_QUOTE_ERROR_CODES = frozenset({
    "invalid_quote_partial_text",
    "quote_partial_text_ambiguous",
    "quote_partial_text_not_found",
    "quote_partial_text_unsupported",
})
QUOTE_ERROR_CODES = frozenset({
    "invalid_quote_reference",
    "invalid_quote_request",
    "unsupported_quote_send_kind",
    "unsupported_quote_type",
    "quote_content_unavailable",
    "quote_sender_unavailable",
    "quote_target_ambiguous",
    "quote_target_mismatch",
    "quote_target_unavailable",
    "message_recalled",
    *PARTIAL_QUOTE_ERROR_CODES,
})
OP_DONE = {"succeeded", "completed", "failed", "expired", "rejected", "cancelled", "needs_review"}
OP_OK = {"succeeded", "completed"}
STICKER_PREP_TTL_SECONDS = 20 * 3600
STICKER_PREP_MAX_ENTRIES = 512
_EXPIRED_PREP_CODES = {"sticker_preparation_expired", "sticker_preparation_not_found"}
_TERMINAL_ASSET_STATES = {"expired", "unsupported", "recalled", "cancelled", "available"}
_TRANSIENT_MEDIA_JOB_REASONS = {
    "cdn_download_failed",
    "tp_media_fetch_failed",
    "sticker_dns_failed",
    "tp_media_dns_failed",
    "transport_unavailable",
    "channels_download_failed",
}


def _asset_can_fetch(asset: dict) -> bool:
    """True when an asset can still be requested through POST /media-transfers.

    In agent-wechat >= 3.4.1, failed image/voice/sticker assets report `state == "failed"` with
    `retryable == True` (a new transfer request starts a fresh download), whereas non-renewable
    failed assets explicitly report `retryable == False`.
    """
    state = asset.get("state")
    if state in _TERMINAL_ASSET_STATES:
        return False
    if state == "failed" and asset.get("retryable") is False:
        return False
    return True


class WeChatError(Exception):
    def __init__(self, status: int, code: str, retryable: bool = False):
        super().__init__(f"agent-wechat {status} {code}")
        self.status, self.code, self.retryable = status, code, retryable


class CursorExpired(Exception):
    pass


class NoAccountYet(Exception):
    pass


@dataclass
class Media:
    data: bytes
    mime: str
    filename: str
    # Large downloads live in a private temp file (named `filename`) instead of memory; `data` is then b"".
    path: str | None = None

    @property
    def size(self) -> int:
        if self.path is not None:
            try:
                return os.path.getsize(self.path)
            except OSError:
                return 0
        return len(self.data)

    def read(self) -> bytes:
        """The whole payload as bytes (loads a file-backed download into memory)."""
        if self.path is None:
            return self.data
        with open(self.path, "rb") as f:
            return f.read()

    def sha256(self) -> str:
        """Hex-encoded SHA-256 digest (streams file-backed media in 64 KiB chunks)."""
        h = hashlib.sha256()
        if self.path is None:
            h.update(self.data)
            return h.hexdigest()
        with open(self.path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()

    def tg_file(self) -> str | io.BytesIO:
        """What to hand Telethon: the temp file's path, or a fresh named in-memory buffer."""
        if self.path is not None:
            return self.path
        f = io.BytesIO(self.data)
        f.name = self.filename
        return f

    def close(self) -> None:
        """Delete the temp file of a file-backed download (no-op for in-memory media)."""
        if self.path is None:
            return
        path, self.path = self.path, None
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


# Downloads up to this size stay in memory; larger ones are streamed to a temp file.
MEDIA_SPILL_BYTES = 1 * 1024 * 1024
LOG_MEDIA_MIN_BYTES = 1 * 1024 * 1024


class _MediaTooLarge(Exception):
    pass


class _DownloadSink:
    """Collects a download in memory and spills it to a private temp file once it grows past `spill`."""

    def __init__(self, spill: int):
        self.spill = spill
        self.size = 0
        self._buf = bytearray()
        self._dir: str | None = None
        self._file = None

    def write(self, chunk: bytes) -> None:
        if self._file is None and len(self._buf) + len(chunk) > self.spill:
            self._dir = tempfile.mkdtemp(prefix="wx-media-")
            self._file = open(os.path.join(self._dir, "download.part"), "wb")
            self._file.write(self._buf)
            self._buf = bytearray()
        if self._file is not None:
            self._file.write(chunk)
        else:
            self._buf += chunk
        self.size += len(chunk)

    def reset(self) -> None:
        self.discard()
        self.size = 0

    def discard(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None
        self._buf = bytearray()

    def finish(self, mime: str, filename: str) -> Media:
        if self._file is None:
            return Media(bytes(self._buf), mime, filename)
        self._file.close()
        self._file = None
        if self._dir is None:
            raise RuntimeError("Spilled media buffer missing temporary directory")
        path = os.path.join(self._dir, _safe_filename(filename))
        os.replace(os.path.join(self._dir, "download.part"), path)
        self._dir = None
        return Media(b"", mime, filename, path=path)


def _safe_filename(name: str) -> str:
    """A plain file name for the temp copy (Telethon uses its basename as the document name)."""
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "", base).strip().lstrip(".-")
    if not base or base == "download.part":
        base = "file.bin"
    if len(base.encode("utf-8")) > 200:
        stem, ext = os.path.splitext(base)
        ext = ext if len(ext) <= 16 else ""
        while stem and len((stem + ext).encode("utf-8")) > 200:
            stem = stem[:-1]
        base = (stem or "file") + ext
    return base


_DEFAULT_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
_SEND_TIMEOUT = httpx.Timeout(120.0, connect=10.0)
_READ_METHODS = {"GET", "HEAD"}
_RETRYABLE_HTTP_ERRORS = (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError)


def _id(value: str) -> str:
    return quote(value, safe="")


class WeChatClient:
    def __init__(self, base_url: str, token: str, account: str = "",
                 *, read_retry_delays: tuple[float, ...] = (1.0, 2.0),
                 poll_initial_delay: float = 0.3,
                 avatar_poll_interval: float = 1.5,
                 recall_timeout: float = 30.0):
        self.base = base_url.rstrip("/") + "/v1/"
        self._token = token
        self.account = account
        self._sticker_preps: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()
        self._read_retry_delays = read_retry_delays
        self._poll_initial_delay = max(0.0, float(poll_initial_delay))
        self._avatar_poll_interval = max(0.0, float(avatar_poll_interval))
        self._recall_timeout = max(0.0, float(recall_timeout))
        # trust_env=False: never route the local daemon (and its token) through a system HTTP proxy.
        # Plain http:// (e.g. loopback 127.0.0.1:6174) needs no TLS CA bundle (~1.3 MiB OpenSSL heap).
        self.http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            verify=not self.base.lower().startswith("http://"),
            timeout=_DEFAULT_TIMEOUT,
        )

    async def close(self) -> None:
        await self.http.aclose()

    # --- plumbing -----------------------------------------------------------
    def _a(self, path: str) -> str:
        return f"accounts/{_id(self.account)}/{path}"

    async def _req(self, method: str, path: str, *, raw: bool = False, **kw) -> Any:
        delays = self._read_retry_delays if method.upper() in _READ_METHODS else ()
        for attempt in range(len(delays) + 1):
            try:
                r = await self.http.request(method, self.base + path, **kw)
                if r.status_code >= 400:
                    raise _response_error(r)
                if raw:
                    return r
                return r.json() if r.content else None
            except _RETRYABLE_HTTP_ERRORS as e:
                if attempt >= len(delays):
                    e._tg_origin = False
                    raise
                delay = delays[attempt]
                log.warning("WeChat %s %s failed (%s: %s); retrying in %.1fs (%d/%d)",
                            method, path, type(e).__name__, e, delay, attempt + 1, len(delays))
                if delay > 0:
                    await asyncio.sleep(delay)
            except httpx.HTTPError as e:
                e._tg_origin = False
                raise
            except WeChatError as e:
                if attempt >= len(delays) or not (e.retryable and e.status >= 500):
                    raise
                delay = delays[attempt]
                log.warning("WeChat %s %s failed (%s); retrying in %.1fs (%d/%d)",
                            method, path, e, delay, attempt + 1, len(delays))
                if delay > 0:
                    await asyncio.sleep(delay)

    async def _stream_content(self, path: str, params: dict, max_bytes: int,
                              spill: int) -> tuple[_DownloadSink, httpx.Headers]:
        """GET a media body chunk by chunk into a sink, resuming with `Range` after a dropped connection.

        Raises _MediaTooLarge once more than `max_bytes` arrive. A daemon that ignores `Range`
        (answers 200 instead of 206) simply makes the download start over.
        """
        sink = _DownloadSink(spill)
        headers: httpx.Headers | None = None
        delays = self._read_retry_delays
        attempt = 0
        try:
            while True:
                # identity: resume offsets must count the bytes as stored, not a compressed transfer
                req_headers = {"Accept-Encoding": "identity"}
                if sink.size:
                    req_headers["Range"] = f"bytes={sink.size}-"
                try:
                    async with self.http.stream("GET", self.base + path, params=params, headers=req_headers,
                                                timeout=httpx.Timeout(600.0, connect=10.0)) as r:
                        if r.status_code == 416 and sink.size:
                            await r.aread()
                            sink.reset()  # the daemon no longer agrees on the size: start over
                            raise WeChatError(416, "range_not_satisfiable", True)
                        if r.status_code >= 400:
                            await r.aread()
                            raise _response_error(r)
                        if r.status_code == 206 and _range_start(r.headers.get("content-range")) != sink.size:
                            await r.aread()
                            sink.reset()  # not the piece we asked for: start over
                            raise WeChatError(416, "range_mismatch", True)
                        if r.status_code != 206 or headers is None:
                            if sink.size:
                                sink.reset()
                            headers = r.headers
                        async for chunk in r.aiter_bytes():  # unbuffered, so a resume offset counts every byte received
                            if sink.size + len(chunk) > max_bytes:
                                raise _MediaTooLarge()
                            sink.write(chunk)
                    return sink, headers
                except _RETRYABLE_HTTP_ERRORS as e:
                    if attempt >= len(delays):
                        e._tg_origin = False
                        raise
                    why = f"{type(e).__name__}: {e}"
                except httpx.HTTPError as e:
                    e._tg_origin = False
                    raise
                except WeChatError as e:
                    if attempt >= len(delays) or not (e.retryable and (e.status >= 500 or e.status == 416)):
                        raise
                    why = str(e)
                delay = delays[attempt]
                attempt += 1
                log.warning("WeChat media download %s interrupted after %d bytes (%s); resuming in %.1fs (%d/%d)",
                            path, sink.size, why, delay, attempt, len(delays))
                if delay > 0:
                    await asyncio.sleep(delay)
        except BaseException:
            sink.discard()
            raise

    # --- account ------------------------------------------------------------
    async def resolve_account(self) -> str:
        data = await self._req("GET", "accounts")
        items = data.get("items", []) if isinstance(data, dict) else data
        ids = [str(i.get("id")) for i in items if i.get("id")]
        if not ids:
            raise NoAccountYet("no WeChat account yet — create one and log in with `wx accounts create` / `wx auth login`")
        if self.account:
            aliases = {str(i.get("alias")) for i in items if i.get("alias")}
            if self.account not in ids and self.account not in aliases:
                raise SystemExit(f"Account '{self.account}' not visible to this token. Available: {ids}")
        elif len(ids) == 1:
            self.account = ids[0]
        else:
            raise SystemExit(f"Set wechat.account in config.toml; this token sees accounts: {ids}")
        return self.account

    async def create_account(self, alias: str = "me") -> str:
        acc = await self._req("POST", "accounts", json={"alias": alias})
        self.account = str(acc["id"])
        return self.account

    async def account_info(self) -> dict:
        """Includes `authenticated` (bool) and `connection` (online / reconnecting / disconnected)."""
        return await self._req("GET", f"accounts/{_id(self.account)}")

    async def own_profile(self, *, refresh: bool = False) -> dict:
        """Fetch the logged-in account's personal profile (`GET /profile`, agent-wechat >= 4.10.0)."""
        params = {"refresh": "true"} if refresh else None
        return await self._req("GET", self._a("profile"), params=params)

    async def own_avatar(self) -> tuple[bytes, str] | None:
        """Fetch the logged-in account's own avatar (`GET /profile/avatar`), or `None` when unset."""
        try:
            r = await self._req("GET", self._a("profile/avatar"), raw=True)
        except WeChatError as e:
            if e.status == 404 and e.code == "own_avatar_not_set":
                return None
            raise
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not ct.startswith("image/") or not r.content:
            return None
        return r.content, ct

    async def own_cover(self) -> tuple[bytes, str] | None:
        """Fetch the logged-in account's Moments cover photo (`GET /profile/cover`), or `None` when unset."""
        try:
            r = await self._req("GET", self._a("profile/cover"), raw=True)
        except WeChatError as e:
            if e.status == 404 and e.code == "own_cover_not_set":
                return None
            raise
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not ct.startswith("image/") or not r.content:
            return None
        return r.content, ct

    async def upload_own_cover(
        self,
        data: bytes,
        *,
        content_type: str = "image/jpeg",
        offset: float | None = None,
    ) -> dict:
        """Upload a new Moments cover photo (`PUT /profile/cover`) and return the refreshed `OwnProfileView`."""
        params: dict[str, str] | None = None
        if offset is not None:
            if isinstance(offset, bool) or not math.isfinite(offset) or offset < -1.0 or offset > 1.0:
                raise ValueError("offset must be a finite float between -1.0 and 1.0")
            params = {"offset": f"{round(float(offset), 4):g}"}
        ct = (content_type or "image/jpeg").split(";")[0].strip().lower() or "image/jpeg"
        return await self._req(
            "PUT",
            self._a("profile/cover"),
            params=params,
            content=data,
            headers={"Content-Type": ct},
            timeout=60.0,
        )

    async def update_own_profile(
        self,
        *,
        nickname: str | None = None,
        gender: str | None = None,
        region: dict[str, str] | None = None,
        signature: str | None = None,
        pat_suffix: str | None = None,
    ) -> dict:
        """Update one or more personal profile fields (`PATCH /profile`) and return the refreshed `OwnProfileView`."""
        body: dict[str, Any] = {}
        if nickname is not None:
            body["nickname"] = nickname
        if gender is not None:
            body["gender"] = gender
        if region is not None:
            body["region"] = {
                "country": str(region.get("country") or ""),
                "province": str(region.get("province") or ""),
                "city": str(region.get("city") or ""),
            }
        if signature is not None:
            body["signature"] = signature
        if pat_suffix is not None:
            body["patSuffix"] = pat_suffix
        if not body:
            raise ValueError("at least one profile field must be provided")
        return await self._req("PATCH", self._a("profile"), json=body)

    async def upload_own_avatar(self, data: bytes, *, content_type: str = "image/png") -> dict:
        """Upload a new personal avatar (`PUT /profile/avatar`) preserving binary `Content-Type`."""
        ct = (content_type or "image/png").split(";")[0].strip().lower() or "image/png"
        return await self._req(
            "PUT",
            self._a("profile/avatar"),
            content=data,
            headers={"Content-Type": ct},
            timeout=60.0,
        )

    async def own_qr_code(self, *, style: str = "classic") -> tuple[bytes, str, str, str]:
        """Fetch personal QR code live (`GET /profile/qr-code`) -> `(bytes, mime, qr_url, qr_footer)`."""
        st = (style or "classic").strip().lower()
        if st not in ("classic", "colorful"):
            raise ValueError(f"unsupported QR style: {style!r}")
        r = await self._req("GET", self._a("profile/qr-code"), params={"style": st}, raw=True)
        ct = (r.headers.get("content-type") or "image/png").split(";")[0].strip().lower() or "image/png"
        qr_url = (r.headers.get("x-qr-code-url") or "").strip()
        qr_footer = unquote((r.headers.get("x-qr-code-footer") or "").strip())
        return r.content, ct, qr_url, qr_footer

    async def reset_own_qr_code(self, *, style: str = "classic") -> tuple[bytes, str, str, str]:
        """Revoke previous personal QR code (`POST /profile/qr-code/reset`) -> `(bytes, mime, qr_url, qr_footer)`."""
        st = (style or "classic").strip().lower()
        if st not in ("classic", "colorful"):
            raise ValueError(f"unsupported QR style: {style!r}")
        r = await self._req("POST", self._a("profile/qr-code/reset"), params={"style": st}, raw=True)
        ct = (r.headers.get("content-type") or "image/png").split(";")[0].strip().lower() or "image/png"
        qr_url = (r.headers.get("x-qr-code-url") or "").strip()
        qr_footer = unquote((r.headers.get("x-qr-code-footer") or "").strip())
        return r.content, ct, qr_url, qr_footer

    async def connect(self) -> dict:
        return await self._req("POST", self._a("connect"), json={})

    async def start_login(self, key: str, force_qr: bool = False) -> dict:
        body = {"strategy": "qr" if force_qr else "auto", "timeoutSeconds": 600,
                "qrRefresh": {"mode": "auto", "maxRefreshes": 3}}
        return await self._req("POST", self._a("auth/login"), json=body, headers={"Idempotency-Key": key})

    async def operation(self, op_id: str) -> dict:
        return await self._req("GET", self._a(f"operations/{_id(op_id)}"))

    async def cancel_operation(self, op_id: str) -> None:
        await self._req("DELETE", self._a(f"operations/{_id(op_id)}"))

    async def login_qr(self, op_id: str, generation: int | None = None) -> bytes:
        params = {"generation": generation} if generation else None
        r = await self._req("GET", self._a(f"operations/{_id(op_id)}/qr"), params=params, raw=True)
        return r.content

    # --- reads --------------------------------------------------------------
    async def thread(self, thread_id: str) -> dict:
        return await self._req("GET", self._a(f"threads/{_id(thread_id)}"))

    async def list_threads(self, limit: int = 20, *, folded: bool | None = None) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if folded is not None:
            params["folded"] = "true" if folded else "false"
        data = await self._req("GET", self._a("threads"), params=params)
        return data.get("items", [])

    async def message(self, message_id: str) -> dict:
        return await self._req("GET", self._a(f"messages/{_id(message_id)}"))

    async def thread_messages(self, thread_id: str, limit: int = 20) -> list[dict]:
        data = await self._req("GET", self._a(f"threads/{_id(thread_id)}/messages"), params={"limit": limit})
        return data.get("items", [])

    async def thread_messages_recent(
        self,
        thread_id: str,
        *,
        limit: int = 200,
        max_pages: int = 3,
        stop_before_ts: int | None = None,
    ) -> list[dict]:
        """Fetch recent messages from a thread (bounded pagination via `nextCursor` when supported)."""
        items: list[dict] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        page_limit = max(1, min(200, int(limit)))
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": page_limit}
            if cursor:
                params["cursor"] = cursor
            data = await self._req("GET", self._a(f"threads/{_id(thread_id)}/messages"), params=params)
            if not isinstance(data, dict):
                break
            raw_items = data.get("items") or []
            added = 0
            page_min_ts: int | None = None
            for m in raw_items:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("id") or "")
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                items.append(m)
                added += 1
                if stop_before_ts is not None:
                    raw_ts = m.get("createdAt") or m.get("sentAt") or m.get("timestamp") or m.get("createTime")
                    mts = _parse_msg_ts(raw_ts)
                    if mts > 0 and (page_min_ts is None or mts < page_min_ts):
                        page_min_ts = mts
            if stop_before_ts is not None and page_min_ts is not None and page_min_ts < stop_before_ts:
                break
            nxt = str(data.get("nextCursor") or "").strip()
            if not nxt or nxt in seen_cursors or added == 0:
                break
            seen_cursors.add(nxt)
            cursor = nxt
        return items

    async def contact(self, username: str) -> dict:
        return await self._req("GET", self._a(f"contacts/{_id(username)}"))

    async def search_contacts(
        self,
        text: str,
        limit: int = 20,
        *,
        relation: str | None = None,
        blocked: bool | None = None,
    ) -> list[dict]:
        """Search cached contacts (`relation`: `all`, `friend`, `non_contact`, `unknown`;
        `blocked`: filter by blacklist flag on agent-wechat >= 4.3.0)."""
        params: dict[str, Any] = {"search": text, "limit": limit}
        if relation:
            params["relation"] = relation
        if blocked is not None:
            params["blocked"] = "true" if blocked else "false"
        data = await self._req("GET", self._a("contacts"), params=params)
        return data.get("items", [])

    async def list_contacts(
        self,
        *,
        search: str = "",
        relation: str | None = "friend",
        blocked: bool | None = None,
        limit: int = 200,
        max_pages: int = 25,
    ) -> list[dict]:
        """List cached contacts with bounded cursor pagination (respects daemon limit <= 200)."""
        items: list[dict] = []
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        q = (search or "").strip()
        page_limit = max(1, min(200, int(limit)))
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": page_limit}
            if q:
                params["search"] = q
            if relation:
                params["relation"] = relation
            if blocked is not None:
                params["blocked"] = "true" if blocked else "false"
            if cursor:
                params["cursor"] = cursor
            data = await self._req("GET", self._a("contacts"), params=params)
            if not isinstance(data, dict):
                break
            raw_items = data.get("items") or []
            added = 0
            has_tombstone = False
            for c in raw_items:
                if not isinstance(c, dict):
                    continue
                if c.get("deleted"):
                    has_tombstone = True
                    continue
                cid = str(c.get("id") or c.get("username") or "").strip()
                if cid and cid not in seen:
                    seen.add(cid)
                    items.append(c)
                    added += 1
            nxt = str(data.get("nextCursor") or "").strip()
            if not nxt or nxt in seen_cursors or (added == 0 and not has_tombstone):
                break
            seen_cursors.add(nxt)
            cursor = nxt
        return items

    # --- friend requests and contact settings -------------------------------
    async def contact_requests(self, *, direction: str | None = None, actionable: bool | None = None,
                               limit: int = 20, cursor: str | None = None) -> dict:
        """One page of request conversations: {"items", "pendingIncomingCount", "nextCursor", ...}.
        Tombstones of rows removed since the list was read are dropped from `items`."""
        params: dict[str, Any] = {"limit": limit}
        if direction:
            params["direction"] = direction
        if actionable is not None:
            params["actionable"] = "true" if actionable else "false"
        if cursor:
            params["cursor"] = cursor
        page = await self._req("GET", self._a("contact-requests"), params=params) or {}
        page["items"] = [i for i in page.get("items") or [] if isinstance(i, dict) and not i.get("deleted")]
        return page

    async def contact_request(self, request_id: str) -> dict:
        return await self._req("GET", self._a(f"contact-requests/{_id(request_id)}"))

    async def accept_contact_request(self, request_id: str, version: str, key: str,
                                     privacy: dict | None = None) -> dict:
        body: dict[str, Any] = {"expectedVersion": version}
        if privacy is not None:
            body["privacy"] = privacy
        op = await self._req("POST", self._a(f"contact-requests/{_id(request_id)}/accept"), json=body,
                             headers={"Idempotency-Key": key}, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def delete_contact_request(self, request_id: str, version: str, key: str | None = None) -> dict:
        """Delete the local request history only; nothing is rejected or cancelled on WeChat."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("DELETE", self._a(f"contact-requests/{_id(request_id)}"),
                             json={"expectedVersion": version}, headers=headers)
        return await self._wait_operation(op)

    async def discover_contact(self, query: str, *, group_id: str | None = None) -> dict:
        """Look a person up on WeChat by exact WeChat ID (or WeCom `@openim` ID, optionally within a `@chatroom`).
        Returns a short-lived `recipientRef` (null when WeChat offers no way to add them), `source`,
        plus `contactId` / `request` when already known."""
        body: dict[str, Any] = {"query": query}
        if group_id:
            body["groupId"] = group_id
        return await self._req("POST", self._a("search/contacts"), json=body, timeout=_SEND_TIMEOUT)

    async def send_contact_request(self, recipient_ref: str, message: str, key: str,
                                   privacy: dict | None = None) -> dict:
        body: dict[str, Any] = {"recipientRef": recipient_ref, "message": message}
        if privacy is not None:
            body["privacy"] = privacy
        op = await self._req("POST", self._a("contact-requests"), json=body,
                             headers={"Idempotency-Key": key}, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def refresh_contact(self, username: str, *, timeout: float = 30) -> dict:
        """Ask WeChat for a contact's latest details (remark and privacy included) and wait for the operation."""
        op = await self._req("POST", self._a(f"contacts/{_id(username)}/refresh"), timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op, timeout)

    async def update_contact_privacy(
        self, username: str, privacy: dict, version: str, key: str | None = None,
    ) -> dict:
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "privacy": privacy},
                             headers=headers, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def set_contact_remark(
        self, username: str, remark: str | None, version: str, key: str | None = None,
    ) -> dict:
        """Set (or, with None, clear) my remark for a contact. `version` is the contact's
        `privacyVersion`; the new name shows a few seconds after WeChat accepts it."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "remark": remark},
                             headers=headers, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def set_contact_description(
        self, username: str, description: str | None, version: str,
    ) -> dict:
        """Set (or, with None, clear) my private description for an ordinary contact (agent-wechat >= 4.15.0)."""
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "description": description},
                             timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def contact_remark_image(self, username: str) -> tuple[bytes, str, str] | None:
        """Download a contact's private remark image `(bytes, mime, etag)` or None when unset (>= 4.15.0)."""
        try:
            r = await self._req(
                "GET", self._a(f"contacts/{_id(username)}/remark-image"),
                raw=True, timeout=_SEND_TIMEOUT,
            )
        except WeChatError as e:
            if e.status == 404 and e.code in ("contact_remark_image_not_set", "not_found", "contact_not_found"):
                return None
            raise
        mime = r.headers.get("content-type", "image/jpeg").split(";")[0].strip().lower()
        if not mime.startswith("image/") or not r.content:
            return None
        etag = (r.headers.get("etag") or "").strip().strip('"')
        return r.content, mime, etag

    async def upload_contact_remark_image(
        self, username: str, data: bytes, *, content_type: str = "image/jpeg",
    ) -> dict:
        """Set or replace a contact's private remark image (`admin` scope, >= 4.15.0)."""
        res = await self._req(
            "PUT",
            self._a(f"contacts/{_id(username)}/remark-image"),
            content=data,
            headers={"Content-Type": content_type},
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def delete_contact_remark_image(self, username: str) -> dict:
        """Remove a contact's private remark image (`admin` scope, >= 4.15.0)."""
        res = await self._req(
            "DELETE",
            self._a(f"contacts/{_id(username)}/remark-image"),
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def set_contact_labels(
        self, username: str, label_ids: list[int], version: str, key: str | None = None,
    ) -> dict:
        """Replace a contact's complete set of labels (`[]` clears all; agent-wechat >= 4.1.0)."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "labelIds": [int(i) for i in label_ids]},
                             headers=headers, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def set_contact_starred(
        self, username: str, starred: bool, version: str, key: str | None = None,
    ) -> dict:
        """Star or unstar a friend (ordinary or WeCom; agent-wechat >= 4.3.0). Takes no Idempotency-Key."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "starred": bool(starred)},
                             headers=headers, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def set_contact_blocked(
        self, username: str, blocked: bool, version: str, key: str | None = None,
    ) -> dict:
        """Block or unblock a friend (ordinary or WeCom; agent-wechat >= 4.3.0). Takes no Idempotency-Key."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("PATCH", self._a(f"contacts/{_id(username)}"),
                             json={"expectedVersion": version, "blocked": bool(blocked)},
                             headers=headers, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def contact_labels(self) -> dict:
        """List saved contact labels `{"items": [...], "refreshPending": bool}` (agent-wechat >= 4.1.0)."""
        data = await self._req("GET", self._a("contact-labels"))
        if not isinstance(data, dict):
            return {"items": [], "refreshPending": False}
        items = [it for it in (data.get("items") or []) if isinstance(it, dict)]
        return {"items": items, "refreshPending": bool(data.get("refreshPending"))}

    async def refresh_contact_labels(self, *, timeout: float = 45) -> dict:
        """Fetch the account's contact labels from WeChat and wait for the operation (agent-wechat >= 4.1.0)."""
        op = await self._req("POST", self._a("contact-labels/refresh"), timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op, timeout)

    async def create_contact_label(self, name: str) -> dict:
        """Create a contact label, or return the existing label with the same name (agent-wechat >= 4.1.0)."""
        op = await self._req("POST", self._a("contact-labels"), json={"name": name}, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def rename_contact_label(self, label_id: int | str, name: str) -> dict:
        """Rename a contact label by ID (agent-wechat >= 4.1.0)."""
        op = await self._req("PATCH", self._a(f"contact-labels/{_id(str(label_id))}"),
                             json={"name": name}, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def delete_contact_label(self, label_id: int | str) -> dict:
        """Delete a contact label by ID; removes it from all contacts (agent-wechat >= 4.1.0)."""
        op = await self._req("DELETE", self._a(f"contact-labels/{_id(str(label_id))}"), timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def sync_contacts(self, *, timeout: float = 180) -> dict:
        """One round of the full contact catalog sync (at most 10 pages or 2 minutes); its `result` says
        whether it is `complete` or can resume (`resumeAvailable`) with another call."""
        op = await self._req("POST", self._a("contact-sync"), json={}, timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op, timeout)

    async def remove_contact(self, username: str, key: str | None = None) -> dict:
        """Remove the friendship; the chat history stays."""
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req("DELETE", self._a(f"contacts/{_id(username)}"), headers=headers,
                             timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op)

    async def _wait_operation(self, op: Any, timeout: float = 120) -> dict:
        if not isinstance(op, dict):
            return {}
        if not op.get("id") or op.get("state") in OP_DONE:
            return op
        return await self._wait(op, lambda o: f"operations/{_id(o['id'])}", OP_DONE, timeout)

    async def search_groups(self, text: str, limit: int = 20) -> list[dict]:
        data = await self._req("GET", self._a("groups"), params={"search": text, "limit": limit})
        return data.get("items", [])

    async def list_groups(
        self,
        *,
        search: str = "",
        limit: int = 200,
        max_pages: int = 15,
    ) -> list[dict]:
        """List cached groups with bounded cursor pagination (respects daemon limit <= 200)."""
        items: list[dict] = []
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        q = (search or "").strip()
        page_limit = max(1, min(200, int(limit)))
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {"limit": page_limit}
            if q:
                params["search"] = q
            if cursor:
                params["cursor"] = cursor
            data = await self._req("GET", self._a("groups"), params=params)
            if not isinstance(data, dict):
                break
            raw_items = data.get("items") or []
            added = 0
            has_tombstone = False
            for g in raw_items:
                if not isinstance(g, dict):
                    continue
                if g.get("deleted"):
                    has_tombstone = True
                    continue
                gid = str(g.get("id") or g.get("roomId") or "").strip()
                if gid and gid not in seen:
                    seen.add(gid)
                    items.append(g)
                    added += 1
            nxt = str(data.get("nextCursor") or "").strip()
            if not nxt or nxt in seen_cursors or (added == 0 and not has_tombstone):
                break
            seen_cursors.add(nxt)
            cursor = nxt
        return items

    async def group_member(self, room: str, username: str) -> dict | None:
        data = await self._req("GET", self._a(f"groups/{_id(room)}/members/{_id(username)}"))
        return data.get("member")

    async def group_member_status(self, room: str, username: str) -> tuple[str, dict | None]:
        """Single-member lookup returning `(state, member_dict_or_None)`."""
        data = await self._req("GET", self._a(f"groups/{_id(room)}/members/{_id(username)}"))
        if not isinstance(data, dict):
            return "", None
        member = data.get("member")
        return str(data.get("state") or "").strip().lower(), (member if isinstance(member, dict) else None)

    async def group_members_sample(self, room: str, *, limit: int = 5) -> list[dict]:
        """Fetch a single small page of non-deleted group members without full pagination."""
        page_limit = max(1, min(200, int(limit)))
        data = await self._req("GET", self._a(f"groups/{_id(room)}/members"), params={"limit": page_limit})
        if not isinstance(data, dict):
            return []
        return [m for m in (data.get("items") or []) if isinstance(m, dict) and not m.get("deleted")]

    async def group_members(self, room: str, *, search: str | None = None) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        q = (search or "").strip()
        while True:
            # agent-wechat's PageQuery accepts limit in 1..=200 (larger values fail with 400 invalid_request).
            params: dict[str, Any] = {"limit": 200}
            if q:
                params["search"] = q
            if cursor:
                params["cursor"] = cursor
            data = await self._req("GET", self._a(f"groups/{_id(room)}/members"), params=params)
            raw_items = data.get("items") or []
            added = 0
            has_tombstone = False
            for m in raw_items:
                if not isinstance(m, dict):
                    continue
                if m.get("deleted"):
                    has_tombstone = True
                    continue
                uid = m.get("id") or m.get("username")
                if uid and uid not in seen:
                    seen.add(uid)
                    items.append(m)
                    added += 1
            nxt = data.get("nextCursor")
            if not nxt or str(nxt) in seen_cursors or (added == 0 and not has_tombstone):
                break
            cursor = str(nxt)
            seen_cursors.add(cursor)
        return items

    # --- group management (needs an admin-scoped daemon token) -------------------
    async def group(self, room: str) -> dict:
        return await self._req("GET", self._a(f"groups/{_id(room)}"))

    async def _group_mutation(self, method: str, path: str, key: str | None = None, body: dict | None = None,
                              timeout: float = 90) -> dict:
        kw: dict[str, Any] = {"timeout": _SEND_TIMEOUT}
        if key:
            kw["headers"] = {"Idempotency-Key": key}
        if body is not None:
            kw["json"] = body
        op = await self._req(method, self._a(path), **kw)
        return await self._wait_operation(op, timeout)

    async def create_group(self, members: list[str], name: str | None, key: str) -> dict:
        body: dict[str, Any] = {"members": members}
        if name:
            body["name"] = name
        return await self._group_mutation("POST", "groups", key, body)

    async def rename_group(self, room: str, name: str, key: str) -> dict:
        return await self._group_mutation("PATCH", f"groups/{_id(room)}", key, {"name": name})

    async def set_group_remark(self, room: str, remark: str, key: str | None = None) -> dict:
        """Set (or with `""`, clear) your private remark for a group (agent-wechat >= 4.1.0)."""
        return await self._group_mutation("PATCH", f"groups/{_id(room)}", key, {"remark": remark})

    async def set_group_saved_to_contacts(self, room: str, saved: bool, key: str | None = None) -> dict:
        """Save a group to or remove it from Contacts (agent-wechat >= 4.1.0)."""
        return await self._group_mutation("PATCH", f"groups/{_id(room)}", key, {"savedToContacts": bool(saved)})

    async def leave_group(self, room: str, key: str) -> dict:
        return await self._group_mutation("POST", f"groups/{_id(room)}/leave", key)

    async def add_group_members(self, room: str, members: list[str], key: str) -> dict:
        return await self._group_mutation("POST", f"groups/{_id(room)}/members", key, {"members": members})

    async def remove_group_members(self, room: str, members: list[str], key: str) -> dict:
        return await self._group_mutation("DELETE", f"groups/{_id(room)}/members", key, {"members": members})

    async def set_my_group_name(self, room: str, name: str, key: str | None = None) -> dict:
        return await self._group_mutation("PUT", f"groups/{_id(room)}/my-name", key, {"displayName": name})

    async def set_group_announcement(self, room: str, text: str, key: str) -> dict:
        """Publish a text-only group announcement (owner/admin only, agent-wechat >= 4.1.0)."""
        return await self._group_mutation("PUT", f"groups/{_id(room)}/announcement", key, {"text": text})

    async def clear_group_announcement(self, room: str, key: str | None = None) -> dict:
        return await self._group_mutation("DELETE", f"groups/{_id(room)}/announcement", key)

    async def add_group_administrator(self, room: str, username: str) -> dict:
        """Promote a group member to administrator (`admin` scope, owner only, >= 4.15.0)."""
        res = await self._req(
            "PUT",
            self._a(f"groups/{_id(room)}/administrators/{_id(username)}"),
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def remove_group_administrator(self, room: str, username: str) -> dict:
        """Demote a group administrator (`admin` scope, owner only, >= 4.15.0)."""
        res = await self._req(
            "DELETE",
            self._a(f"groups/{_id(room)}/administrators/{_id(username)}"),
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def set_group_join_approval(self, room: str, required: bool) -> dict:
        """Toggle whether new members require owner/admin approval (`admin` scope, owner only, >= 4.15.0)."""
        res = await self._req(
            "PUT",
            self._a(f"groups/{_id(room)}/join-approval"),
            json={"required": bool(required)},
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def group_pins(self, room: str) -> list[dict]:
        """List messages currently pinned at the top of a group (`read` scope, >= 4.15.0)."""
        data = await self._req("GET", self._a(f"groups/{_id(room)}/pins"), timeout=_SEND_TIMEOUT)
        if not isinstance(data, dict):
            return []
        return [it for it in (data.get("items") or []) if isinstance(it, dict)]

    async def pin_group_message(
        self, room: str, message_id: str, *, replace_earliest: bool = False,
    ) -> dict:
        """Pin a saved message in a group (`admin` scope, >= 4.15.0)."""
        body: dict[str, Any] = {"messageId": str(message_id)}
        if replace_earliest:
            body["replaceEarliest"] = True
        res = await self._req(
            "POST",
            self._a(f"groups/{_id(room)}/pins"),
            json=body,
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def unpin_group_message(self, room: str, pin_id: int) -> dict:
        """Remove a pinned message from a group (`admin` scope, >= 4.15.0)."""
        res = await self._req(
            "DELETE",
            self._a(f"groups/{_id(room)}/pins/{int(pin_id)}"),
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def group_qr_code(self, room: str) -> tuple[bytes, str, str]:
        """Fetch a joined group's live invite QR code `(bytes, mime, qr_url)` (agent-wechat >= 4.1.0)."""
        r = await self._req("GET", self._a(f"groups/{_id(room)}/qr-code"), raw=True, timeout=_SEND_TIMEOUT)
        mime = r.headers.get("content-type", "image/png").split(";")[0].strip().lower()
        if not mime.startswith("image/") or not r.content:
            raise WeChatError(502, "group_qr_code_unavailable", True)
        qr_url = (r.headers.get("x-qr-code-url") or "").strip()
        return r.content, mime, qr_url

    async def set_thread_muted(self, thread_id: str, muted: bool, key: str | None = None) -> dict:
        return await self._group_mutation("PUT", f"threads/{_id(thread_id)}/notifications", key,
                                          {"muted": bool(muted)})

    async def set_thread_pinned(self, thread_id: str, pinned: bool, key: str | None = None) -> dict:
        """Pin or unpin a chat (ordinary direct, group, or WeCom chat; `admin` scope)."""
        return await self._group_mutation("PUT", f"threads/{_id(thread_id)}/pin", key,
                                          {"pinned": bool(pinned)})

    async def set_thread_folded(self, thread_id: str, folded: bool) -> dict:
        """Fold a muted chat into 'Minimized Groups' (折叠的群聊) or unfold it (agent-wechat >= 4.3.0, `admin` scope)."""
        return await self._group_mutation("PUT", f"threads/{_id(thread_id)}/fold", None,
                                          {"folded": bool(folded)})

    async def set_thread_typing(
        self, thread_id: str, *, active: bool = True, mode: str = "typing",
    ) -> dict:
        """Send or clear a typing or voice-recording indicator in a 1:1 personal chat (agent-wechat >= 4.8.0, `send` scope)."""
        if mode not in ("typing", "recording"):
            raise ValueError(f"typing mode must be 'typing' or 'recording', got {mode!r}")
        res = await self._req(
            "PUT",
            self._a(f"threads/{_id(thread_id)}/typing"),
            json={"active": bool(active), "mode": mode},
            timeout=_TYPING_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def refresh_group(self, room: str, *, members: bool = False, timeout: float = 45) -> dict:
        """Ask WeChat for the latest group details (or member list) and wait for the operation."""
        path = f"groups/{_id(room)}/members/refresh" if members else f"groups/{_id(room)}/refresh"
        op = await self._req("POST", self._a(path), timeout=_SEND_TIMEOUT)
        return await self._wait_operation(op, timeout)

    # --- transfers (agent-wechat >= 4.1.0) ---------------------------------
    async def pending_transfers(self, *, direction: str | None = None) -> list[dict]:
        """List pending WeChat transfers still waiting for their receiver (read scope, newest first, up to 200)."""
        params = {"direction": direction} if direction in ("sent", "received") else None
        data = await self._req("GET", self._a("transfers"), params=params)
        if not isinstance(data, dict):
            return []
        return [item for item in (data.get("items") or []) if isinstance(item, dict)]

    async def accept_transfer(self, message_id: str) -> dict:
        """Accept a received pending transfer (admin scope). Moves real money; checks status before and after."""
        res = await self._req(
            "POST", self._a(f"messages/{_id(message_id)}/transfer/accept"), timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def refuse_transfer(self, message_id: str) -> dict:
        """Send back (refuse) a received pending transfer (admin scope). Checks status before and after."""
        res = await self._req(
            "POST", self._a(f"messages/{_id(message_id)}/transfer/refuse"), timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    # --- red packets (agent-wechat >= 4.7.0) -------------------------------
    async def red_packet(
        self,
        message_id: str,
        *,
        detail: bool = False,
        offset: int | None = None,
        before_timestamp: str | None = None,
        limit: int | None = None,
    ) -> dict:
        """Inspect an ordinary red packet's cover state, receipt details, or paginated claims (`read` scope)."""
        params: dict[str, Any] = {}
        if detail:
            params["detail"] = "true"
        if offset is not None:
            params["offset"] = str(int(offset))
        if before_timestamp:
            params["beforeTimestamp"] = str(before_timestamp)
        if limit is not None:
            params["limit"] = str(int(limit))
        res = await self._req(
            "GET",
            self._a(f"messages/{_id(message_id)}/red-packet"),
            params=params or None,
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def open_red_packet(self, message_id: str) -> dict:
        """Open an eligible ordinary red packet (`admin` scope). Moves real money; POST is never retried."""
        res = await self._req(
            "POST",
            self._a(f"messages/{_id(message_id)}/red-packet/open"),
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    # --- favorites (agent-wechat >= 4.1.0) ---------------------------------
    async def favorites(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
        tag: int | None = None,
        fav_type: str | None = None,
    ) -> dict:
        """List saved favorites, newest change first (`read` scope)."""
        params: dict[str, Any] = {"limit": max(1, min(200, int(limit)))}
        if cursor:
            params["cursor"] = cursor
        if tag is not None:
            params["tag"] = int(tag)
        if fav_type:
            params["type"] = fav_type
        data = await self._req("GET", self._a("favorites"), params=params)
        if not isinstance(data, dict):
            return {"items": [], "nextCursor": None, "usage": None}
        return {
            "items": [it for it in (data.get("items") or []) if isinstance(it, dict)],
            "nextCursor": data.get("nextCursor"),
            "usage": data.get("usage") if isinstance(data.get("usage"), dict) else None,
        }

    async def favorite(self, fav_id: int | str) -> dict:
        """Read one saved favorite with type-specific details (`read` scope)."""
        data = await self._req("GET", self._a(f"favorites/{_id(str(fav_id))}"))
        return data if isinstance(data, dict) else {}

    async def add_favorite(
        self,
        *,
        message_id: str | None = None,
        text: str | None = None,
        note_text: str | None = None,
        note_blocks: list[dict[str, Any]] | None = None,
    ) -> dict:
        """Add a chat message (text/link/location/image/video), standalone text, plain-text note
        (agent-wechat >= 4.4.0), or rich media note (`note_blocks`, >= 4.5.0) to WeChat Favorites
        (`admin` scope). Exactly one of `message_id`, `text`, `note_text`, or `note_blocks` must be provided."""
        provided = sum(x is not None for x in (message_id, text, note_text, note_blocks))
        if provided != 1:
            raise ValueError("Specify exactly one of message_id, text, note_text, or note_blocks")
        timeout = _SEND_TIMEOUT
        if message_id is not None:
            body: dict[str, Any] = {"messageId": str(message_id)}
        elif text is not None:
            body = {"text": str(text)}
        elif note_text is not None:
            body = {"note": {"text": str(note_text)}}
        else:
            body = {"note": {"blocks": list(note_blocks or [])}}
            timeout = httpx.Timeout(600.0, connect=10.0)
        res = await self._req(
            "POST", self._a("favorites"), json=body, timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def edit_favorite_note(
        self,
        fav_id: int | str,
        text: str | None = None,
        *,
        blocks: list[dict[str, Any]] | None = None,
    ) -> dict:
        """Replace the text or rich media blocks of a Favorites note (`admin` scope, >= 4.4.0 / >= 4.5.0)."""
        if (text is None) == (blocks is None):
            raise ValueError("Specify exactly one of text or blocks")
        if blocks is not None:
            body: dict[str, Any] = {"blocks": list(blocks)}
            timeout = httpx.Timeout(600.0, connect=10.0)
        else:
            body = {"text": str(text)}
            timeout = _SEND_TIMEOUT
        res = await self._req(
            "PUT",
            self._a(f"favorites/{_id(str(fav_id))}/note"),
            json=body,
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def favorite_item_media(self, fav_id: int | str, data_id: str) -> list[dict]:
        """List downloadable attachment copies for one item inside a favorite (`media` scope, >= 4.5.0)."""
        data = await self._req(
            "GET", self._a(f"favorites/{_id(str(fav_id))}/items/{_id(str(data_id))}/media"),
        )
        return [a for a in (data.get("items") or []) if isinstance(a, dict)] if isinstance(data, dict) else []

    async def _start_favorite_item_media_transfer(
        self, fav_id: int | str, data_id: str, payload: dict[str, Any],
    ) -> dict:
        """Start a favorite-item media transfer job, retrying transient 503 media_queue_full responses."""
        return await self._start_media_transfer_at(
            self._a(f"favorites/{_id(str(fav_id))}/items/{_id(str(data_id))}/media-transfers"),
            f"favorite item media transfer for {fav_id}/{data_id}",
            payload,
        )

    async def ensure_favorite_item_asset(
        self,
        fav_id: int | str,
        data_id: str,
        item_kind: str,
        max_bytes: int,
        *,
        thumbnail: bool = False,
    ) -> dict | str:
        """Ensure a favorite item's requested attachment copy is cached on the daemon (`>= 4.5.0`).

        Returns the ready `MediaAsset` descriptor dict (streamable via `open_media_content_stream`)
        or a machine-readable / Chinese failure reason string.
        """
        kind = (item_kind or "").strip().lower()
        if kind == "sight":
            kind = "video"
        variant_order = (
            ("thumbnail", "standard", "original") if (thumbnail and kind == "image")
            else ("thumbnail",) if thumbnail
            else ("original", "standard", "thumbnail") if kind == "image"
            else ("original", "normal") if kind == "video"
            else ("original",)
        )
        res = await self._ensure_media_asset(
            fetch_assets=lambda: self.favorite_item_media(fav_id, data_id),
            start_transfer=lambda payload: self._start_favorite_item_media_transfer(fav_id, data_id, payload),
            job_path_fn=lambda j: f"media-jobs/{_id(j['id'])}",
            eligible=lambda a: _item_asset_eligible(a, kind, thumbnail=thumbnail),
            variant_order=variant_order,
            max_bytes=max_bytes,
            fallback_quality="thumbnail" if thumbnail else "best",
            diag_label=f"fav:{fav_id}/{data_id}",
            retry_log_label=f"favorite item media job %s for {fav_id}/{data_id}",
            empty_eligible_result="unsupported_media",
            check_actual_variant=True,
        )
        if res is None:
            raise RuntimeError("Favorite item media download returned None")
        return res

    async def download_favorite_note_html(
        self, fav_id: int | str, data_id: str, max_bytes: int = 2 * 1024 * 1024,
    ) -> str | None:
        """Download and decode a note favorite's `WeNoteHtmlFile` HTML body (`>= 4.5.0`)."""
        asset = await self.ensure_favorite_item_asset(
            fav_id, data_id, "note_html", max_bytes, thumbnail=False,
        )
        if not isinstance(asset, dict) or not asset.get("id"):
            return None
        try:
            sink, _headers = await self._stream_content(
                self._a(f"media/{_id(str(asset['id']))}/content"),
                {},
                max_bytes,
                max_bytes + 1,
            )
        except _MediaTooLarge:
            return None
        media = sink.finish("text/html", "WeNoteHtmlFile.htm")
        try:
            return media.read().decode("utf-8", errors="replace")
        finally:
            media.close()

    @asynccontextmanager
    async def open_media_content_stream(
        self,
        asset_id: str,
        *,
        representation: str | None = None,
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        download: bool = False,
        filename: str | None = None,
        method: str = "GET",
    ) -> AsyncIterator[httpx.Response]:
        """Stream a daemon media asset (`GET`/`HEAD /media/{id}/content`; v4.6.0+ streams uncached videos on demand)."""
        params: dict[str, Any] = {}
        if representation in ("original", "preview"):
            params["representation"] = representation
        if download:
            params["download"] = "1"
            if filename:
                params["filename"] = filename
        async with self._open_content_stream(
            self._a(f"media/{_id(str(asset_id))}/content"),
            params=params or None,
            range_header=range_header,
            if_range=if_range,
            if_none_match=if_none_match,
            method=method,
        ) as resp:
            yield resp

    @asynccontextmanager
    async def open_favorite_channels_stream(
        self,
        fav_id: int | str,
        *,
        variant: str = "full",
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        download: bool = False,
        filename: str | None = None,
        method: str = "GET",
    ) -> AsyncIterator[httpx.Response]:
        """Stream a Channels favorite's cover or video (`GET`/`HEAD /favorites/{id}/channels/content`, >= 4.5.0)."""
        params: dict[str, Any] = {}
        if variant in ("full", "thumb"):
            params["variant"] = variant
        if download:
            params["download"] = "1"
            if filename:
                params["filename"] = filename
        async with self._open_content_stream(
            self._a(f"favorites/{_id(str(fav_id))}/channels/content"),
            params=params or None,
            range_header=range_header,
            if_range=if_range,
            if_none_match=if_none_match,
            method=method,
        ) as resp:
            yield resp

    async def update_favorite_tags(
        self,
        fav_id: int | str,
        *,
        add_tags: list[int | str] | None = None,
        remove_tags: list[int | str] | None = None,
    ) -> dict:
        """Add and/or remove tags on one favorite (`admin` scope, synchronous 200)."""
        body: dict[str, Any] = {}
        if add_tags:
            body["addTags"] = list(add_tags)
        if remove_tags:
            body["removeTags"] = list(remove_tags)
        res = await self._req(
            "PATCH", self._a(f"favorites/{_id(str(fav_id))}"), json=body, timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def set_favorite_starred(self, fav_id: int | str, starred: bool) -> dict:
        """Star or unstar one favorite on WeChat (`admin` scope, synchronous 200, >= 4.15.0)."""
        res = await self._req(
            "PATCH",
            self._a(f"favorites/{_id(str(fav_id))}"),
            json={"starred": bool(starred)},
            timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def delete_favorite(self, fav_id: int | str) -> dict:
        """Delete a favorite on WeChat (`admin` scope, synchronous 200)."""
        res = await self._req("DELETE", self._a(f"favorites/{_id(str(fav_id))}"), timeout=_SEND_TIMEOUT)
        return res if isinstance(res, dict) else {}

    async def favorite_tags(self) -> list[dict]:
        """List saved Favorites tags with item counts (`read` scope)."""
        data = await self._req("GET", self._a("favorite-tags"))
        if not isinstance(data, dict):
            return []
        return [t for t in (data.get("tags") or []) if isinstance(t, dict)]

    async def rename_favorite_tag(self, tag_id: int | str, name: str) -> dict:
        """Rename a Favorites tag on WeChat (`admin` scope, synchronous 200)."""
        res = await self._req(
            "PATCH", self._a(f"favorite-tags/{_id(str(tag_id))}"), json={"name": name}, timeout=_SEND_TIMEOUT,
        )
        return res if isinstance(res, dict) else {}

    async def delete_favorite_tag(self, tag_id: int | str) -> dict:
        """Delete a Favorites tag on WeChat (`admin` scope, synchronous 200)."""
        res = await self._req("DELETE", self._a(f"favorite-tags/{_id(str(tag_id))}"), timeout=_SEND_TIMEOUT)
        return res if isinstance(res, dict) else {}

    # --- moments (agent-wechat >= 4.1.0) -----------------------------------
    async def moments(
        self,
        *,
        author: str | None = None,
        before: str | None = None,
        limit: int = 20,
        refresh: bool = False,
        pinned: bool = False,
    ) -> dict:
        """List the Moments feed or one author's album (or pinned posts, >= 4.15.0), newest first (`read` scope)."""
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if author:
            params["author"] = author
        if before:
            params["before"] = before
        if refresh:
            params["refresh"] = "true"
        if pinned:
            params["pinned"] = "true"
        data = await self._req("GET", self._a("moments"), params=params, timeout=_SEND_TIMEOUT)
        if not isinstance(data, dict):
            return {"items": [], "next": None, "notice": None}
        return {
            "items": [it for it in (data.get("items") or []) if isinstance(it, dict)],
            "next": data.get("next"),
            "notice": data.get("notice"),
        }

    async def moment(self, moment_id: str, *, refresh: bool = False) -> dict:
        """Read one Moments post (`read` scope; `refresh=True` re-reads from WeChat)."""
        params = {"refresh": "true"} if refresh else None
        data = await self._req(
            "GET", self._a(f"moments/{_id(str(moment_id))}"), params=params, timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    @asynccontextmanager
    async def _open_content_stream(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        method: str = "GET",
    ) -> AsyncIterator[httpx.Response]:
        """Stream a media content endpoint from the daemon with Range/If-Range/If-None-Match & HEAD pass-through."""
        req_method = "HEAD" if str(method or "GET").upper() == "HEAD" else "GET"
        req_headers: dict[str, str] = {"Accept-Encoding": "identity"}
        if range_header:
            req_headers["Range"] = range_header
        if if_range:
            req_headers["If-Range"] = if_range
        if if_none_match:
            req_headers["If-None-Match"] = if_none_match
        timeout = httpx.Timeout(600.0, connect=10.0, read=60.0)
        delays = self._read_retry_delays
        stream_ctx = None
        resp: httpx.Response | None = None
        for attempt in range(len(delays) + 1):
            ctx = self.http.stream(
                req_method,
                self.base + path,
                params=params or None,
                headers=req_headers,
                timeout=timeout,
            )
            try:
                r = await ctx.__aenter__()
            except _RETRYABLE_HTTP_ERRORS as e:
                if attempt >= len(delays):
                    e._tg_origin = False
                    raise
                delay = delays[attempt]
                log.warning(
                    "WeChat %s %s stream failed (%s: %s); retrying in %.1fs (%d/%d)",
                    req_method, path, type(e).__name__, e, delay, attempt + 1, len(delays),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
            except httpx.HTTPError as e:
                e._tg_origin = False
                raise
            if r.status_code >= 400 and r.status_code != 416:
                try:
                    await r.aread()
                    err = _response_error(r)
                finally:
                    await ctx.__aexit__(None, None, None)
                if attempt < len(delays) and err.retryable and err.status >= 500:
                    delay = delays[attempt]
                    log.warning(
                        "WeChat %s %s stream failed (%s); retrying in %.1fs (%d/%d)",
                        req_method, path, err, delay, attempt + 1, len(delays),
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                raise err
            stream_ctx = ctx
            resp = r
            break
        if stream_ctx is None or resp is None:
            raise RuntimeError("Stream request loop exited without a response")
        try:
            yield resp
        finally:
            await stream_ctx.__aexit__(None, None, None)

    @asynccontextmanager
    async def open_moment_media_stream(
        self,
        moment_id: str,
        index: int,
        *,
        variant: str = "full",
        range_header: str | None = None,
        if_range: str | None = None,
        if_none_match: str | None = None,
        download: bool = False,
        filename: str | None = None,
        method: str = "GET",
    ) -> AsyncIterator[httpx.Response]:
        """Stream one Moments media item (photo, video, Channels video or cover) with HTTP Range & HEAD pass-through."""
        params: dict[str, Any] = {}
        if variant in ("full", "thumb"):
            params["variant"] = variant
        if download:
            params["download"] = "1"
            if filename:
                params["filename"] = filename
        async with self._open_content_stream(
            self._a(f"moments/{_id(str(moment_id))}/media/{int(index)}/content"),
            params=params or None,
            range_header=range_header,
            if_range=if_range,
            if_none_match=if_none_match,
            method=method,
        ) as resp:
            yield resp

    async def moment_media(self, moment_id: str, index: int, *, variant: str = "full") -> tuple[bytes, str]:
        """Download one photo, video or thumbnail from a Moments post (`media` scope)."""
        params = {"variant": variant} if variant in ("full", "thumb") else None
        r = await self._req(
            "GET", self._a(f"moments/{_id(str(moment_id))}/media/{int(index)}/content"),
            params=params, raw=True, timeout=_SEND_TIMEOUT,
        )
        mime = r.headers.get("content-type", "application/octet-stream").split(";")[0].strip().lower()
        if not r.content:
            raise WeChatError(502, "moment_media_unavailable", True)
        return r.content, mime

    async def like_moment(self, moment_id: str) -> dict:
        """Like a Moments post and return the updated post (`send` scope, agent-wechat >= 4.2.0)."""
        data = await self._req(
            "PUT", self._a(f"moments/{_id(str(moment_id))}/like"), timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    async def unlike_moment(self, moment_id: str) -> dict:
        """Remove this account's like from a Moments post and return the updated post (`send` scope, >= 4.2.0)."""
        data = await self._req(
            "DELETE", self._a(f"moments/{_id(str(moment_id))}/like"), timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    async def comment_moment(
        self,
        moment_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        key: str | None = None,
        timeout: float = 60,
    ) -> dict:
        """Comment on a Moments post or reply to one of its comments (`send` scope, >= 4.2.0).
        Polls the returned `moment_comment` operation until it settles (never retries on `needs_review`)."""
        body: dict[str, Any] = {"text": text}
        if reply_to:
            body["replyTo"] = str(reply_to)
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req(
            "POST", self._a(f"moments/{_id(str(moment_id))}/comments"),
            json=body, headers=headers, timeout=_SEND_TIMEOUT,
        )
        return await self._wait_operation(op, timeout)

    async def delete_moment_comment(self, moment_id: str, comment_id: str) -> dict:
        """Delete one of this account's Moments comments and return the updated post (`send` scope, >= 4.2.0)."""
        data = await self._req(
            "DELETE", self._a(f"moments/{_id(str(moment_id))}/comments/{_id(str(comment_id))}"),
            timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    async def post_moment(
        self,
        content: dict[str, Any],
        *,
        visibility: dict[str, Any] | None = None,
        mentions: list[str] | None = None,
        key: str | None = None,
        timeout: float = 360.0,
    ) -> dict:
        """Publish a Moments post (`text` / `images` / `video`) and poll its `moment_post` operation (`send` scope, >= 4.3.0).
        Never retries automatically on `needs_review`."""
        body: dict[str, Any] = {"content": content}
        if visibility is not None:
            body["visibility"] = visibility
        if mentions:
            body["mentions"] = list(mentions)
        headers = {"Idempotency-Key": key} if key else None
        op = await self._req(
            "POST", self._a("moments"), json=body, headers=headers, timeout=_SEND_TIMEOUT,
        )
        return await self._wait_operation(op, timeout)

    async def delete_moment(self, moment_id: str) -> dict:
        """Delete one of this account's own Moments posts (`send` scope, >= 4.3.0, takes no Idempotency-Key)."""
        data = await self._req(
            "DELETE", self._a(f"moments/{_id(str(moment_id))}"), timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    async def set_moment_pinned(self, moment_id: str, pinned: bool) -> dict:
        """Pin or unpin one of this account's own Moments posts (`send` scope, >= 4.15.0, takes no Idempotency-Key)."""
        data = await self._req(
            "PATCH",
            self._a(f"moments/{_id(str(moment_id))}"),
            json={"pinned": bool(pinned)},
            timeout=_SEND_TIMEOUT,
        )
        return data if isinstance(data, dict) else {}

    async def moment_notices(
        self,
        *,
        unread: bool = False,
        before: str | None = None,
        limit: int = 20,
    ) -> dict:
        """List Moments interaction notices (likes, comments, replies, mentions), newest first (`read` scope, >= 4.2.0)."""
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if unread:
            params["unread"] = "true"
        if before:
            params["before"] = str(before)
        data = await self._req("GET", self._a("moment-notices"), params=params, timeout=_SEND_TIMEOUT)
        if not isinstance(data, dict):
            return {"items": [], "next": None}
        return {
            "items": [it for it in (data.get("items") or []) if isinstance(it, dict)],
            "next": data.get("next"),
        }

    async def mark_moment_notices_read(self) -> dict:
        """Mark stored Moments notices read and notify other devices (`read-state` scope, >= 4.5.0).
        Takes no Idempotency-Key: repeating it leaves the same state."""
        data = await self._req("POST", self._a("moment-notices/read"), timeout=_SEND_TIMEOUT)
        return data if isinstance(data, dict) else {}

    async def moments_status(self) -> dict:
        """Read local Moments feed indicator and unread notice count (`read` scope, >= 4.11.0)."""
        data = await self._req("GET", self._a("moments/status"))
        if not isinstance(data, dict):
            return {"feed": None, "unreadNoticeCount": 0}
        feed = data.get("feed")
        try:
            unread_cnt = max(0, int(data.get("unreadNoticeCount") or 0))
        except (TypeError, ValueError):
            unread_cnt = 0
        return {
            "feed": feed if isinstance(feed, dict) else None,
            "unreadNoticeCount": unread_cnt,
        }

    async def mark_moments_read(self, *, up_to: int | None = None) -> dict:
        """Mark stored Moments feed indicator read locally (`read-state` scope, >= 4.11.0).
        Takes no Idempotency-Key: repeating it leaves the same state."""
        kw: dict[str, Any] = {}
        if up_to is not None:
            if isinstance(up_to, bool) or not isinstance(up_to, int) or up_to <= 0 or up_to > 0x7FFF_FFFE:
                raise ValueError(f"up_to must be an integer in 1..2147483646, not {up_to!r}")
            kw["json"] = {"upTo": up_to}
        data = await self._req("POST", self._a("moments/read"), timeout=_SEND_TIMEOUT, **kw)
        return data if isinstance(data, dict) else {}

    async def cached_avatar(self, username: str) -> bytes | None:
        """One local avatar lookup with no retries or remote refresh. Only 404 means missing."""
        url = self.base + self._a(f"avatars/{_id(username)}")
        try:
            r = await self.http.get(url, timeout=5.0)
        except httpx.HTTPError as e:
            e._tg_origin = False
            raise
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise _response_error(r)
        if not r.headers.get("content-type", "").startswith("image/") or not r.content:
            return b""
        return r.content

    async def avatar(self, username: str) -> bytes | None:
        try:
            r = await self._req("GET", self._a(f"avatars/{_id(username)}"), raw=True)
        except WeChatError:
            return None
        return r.content if r.headers.get("content-type", "").startswith("image/") else None

    async def card_avatar(self, message_id: str, *, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        """Fetch the avatar image for a saved contact-card message (`GET /messages/{id}/card-avatar`)."""
        try:
            r = await self._req("GET", self._a(f"messages/{_id(message_id)}/card-avatar"), raw=True)
        except (WeChatError, httpx.HTTPError):
            return None
        ct = r.headers.get("content-type", "").split(";")[0].strip().lower()
        if not ct.startswith("image/") or not r.content or len(r.content) > max_bytes:
            return None
        return r.content

    async def fetch_avatar(self, username: str, wait: float = 60.0,
                           retry_delays: tuple[float, ...] = (1, 2, 4),
                           *, room_id: str | None = None,
                           force_refresh: bool = False) -> tuple[bytes | None, str]:
        """(avatar, "") — or (None, why not). The daemon only caches avatars it has seen, so ask WeChat first.

        When `force_refresh=True`, bypass the daemon's cached avatar and call `POST /avatars/{id}/refresh`
        to download the latest avatar from WeChat (falling back to any existing cached avatar if refresh fails).

        For Enterprise WeChat (`@openim`) group members, supplying `room_id` (`@chatroom` or `@im.chatroom`)
        passes `{"roomId": room_id}` so WeChat's `getopenimcontact` CGI can resolve non-friend group members.
        """
        if not force_refresh and (data := await self.avatar(username)):
            return data, ""
        payload: dict[str, Any] = {}
        if room_id and is_group_id(room_id) and username.endswith("@openim"):
            payload["roomId"] = room_id
        try:
            op = await self._req("POST", self._a(f"avatars/{_id(username)}/refresh"), json=payload)
        except WeChatError as e:
            if payload and e.status == 400:
                try:
                    op = await self._req("POST", self._a(f"avatars/{_id(username)}/refresh"), json={})
                except WeChatError as e2:
                    if force_refresh and (fallback := await self.avatar(username)):
                        return fallback, ""
                    return None, f"refresh refused: {e2.code}"
            else:
                if force_refresh and (fallback := await self.avatar(username)):
                    return fallback, ""
                return None, f"refresh refused: {e.code}"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while op.get("state") not in ("succeeded", "failed", "expired", "rejected", "cancelled", "needs_review") \
                and loop.time() < deadline:
            if self._avatar_poll_interval > 0:
                await asyncio.sleep(self._avatar_poll_interval)
            else:
                await asyncio.sleep(0)
            try:
                op = await self.operation(op["id"])
            except WeChatError as e:
                if force_refresh and (fallback := await self.avatar(username)):
                    return fallback, ""
                return None, f"refresh poll failed: {e.code}"
        state = op.get("state")
        if state != "succeeded":
            if force_refresh and (fallback := await self.avatar(username)):
                return fallback, ""
            result = op.get("result") or {}
            code = result.get("code") if isinstance(result, dict) else None
            return None, f"refresh {state or 'unknown'}: {code or result or 'no details'}"
        for delay in (0, *retry_delays):  # the daemon's profile reader can lag a moment behind the write
            await asyncio.sleep(delay)
            if data := await self.avatar(username):
                return data, ""
        return None, "refresh succeeded but the avatar is still not readable"

    async def mark_read(self, thread_id: str) -> None:
        t = await self.thread(thread_id)
        if t.get("unreadCount") or t.get("markedUnread") or t.get("badgeCount"):
            await self._req("POST", self._a(f"threads/{_id(thread_id)}/read-state"),
                            json={"expectedVersion": t["readStateVersion"]})

    # --- events -------------------------------------------------------------
    async def latest_cursor(self) -> str:
        """Read the newest event cursor without replaying history (first start / cursor recovery)."""
        page = await self._req("GET", self._a("events"), params={"newest": "true", "limit": 1})
        return str(page.get("nextCursor") or "0")

    async def ack(self, consumer: str, cursor: str) -> None:
        await self._req("POST", self._a(f"consumers/{_id(consumer)}/ack"), json={"cursor": cursor})

    async def stream(self, after: str) -> AsyncIterator[dict]:
        """Server-sent events after `after`. Ends when the connection drops."""
        timeout = httpx.Timeout(10.0, read=60.0)  # server keepalives every ~15s
        try:
            async with self.http.stream("GET", self.base + self._a("events/stream"), params={"after": after},
                                        headers={"Accept": "text/event-stream"}, timeout=timeout) as r:
                if r.status_code >= 400:
                    await r.aread()
                    err = _response_error(r)
                    if err.code == "event_cursor_expired":
                        raise CursorExpired()
                    code = err.code if err.code != "request_failed" else "stream_failed"
                    raise WeChatError(err.status, code, err.retryable or err.status >= 500)
                data: list[str] = []
                ev_type = ev_id = ""
                async for line in r.aiter_lines():
                    if line == "":
                        if data:
                            payload = json.loads("\n".join(data))
                            if ev_type == "error":
                                code = (payload.get("error") or {}).get("code", "stream_failed")
                                if code == "event_cursor_expired":
                                    raise CursorExpired()
                                raise WeChatError(500, code, True)
                            payload.setdefault("cursor", ev_id)
                            yield payload
                        data, ev_type, ev_id = [], "", ""
                    elif line.startswith("data:"):
                        data.append(line[5:].removeprefix(" "))
                    elif line.startswith("event:"):
                        ev_type = line[6:].strip()
                    elif line.startswith("id:"):
                        ev_id = line[3:].strip()
        except httpx.HTTPError as e:
            e._tg_origin = False
            raise

    # --- sending ------------------------------------------------------------
    async def send_text(self, thread_id: str, text: str, key: str, quote_ref: dict | None = None,
                        mentions: dict | None = None) -> dict:
        body: dict = {"threadId": thread_id, "text": text}
        if quote_ref or mentions:
            body = {"kind": "text", **body}
        if quote_ref:
            body["quote"] = quote_ref
        if mentions:
            body["mentions"] = mentions
        intent = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                                 timeout=_SEND_TIMEOUT)
        res = await self._wait(intent, lambda i: f"sends/{_id(i['id'])}", SEND_DONE, 120)
        _log_send_failure("text", thread_id, key, res)
        return res

    async def send_contact_card(self, thread_id: str, contact_id: str, key: str) -> dict:
        body = {"kind": "contact_card", "threadId": thread_id, "contactId": contact_id}
        intent = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                                 timeout=_SEND_TIMEOUT)
        res = await self._wait(intent, lambda i: f"sends/{_id(i['id'])}", SEND_DONE, 120)
        _log_send_failure("contact_card", contact_id, key, res)
        return res

    async def send_location(
        self,
        thread_id: str,
        latitude: float,
        longitude: float,
        name: str,
        key: str,
        *,
        address: str | None = None,
        coordinate_system: str | None = None,
    ) -> dict:
        """Send a static location pin (`kind: "location"`, agent-wechat >= 4.15.0). Coordinates default to WGS-84."""
        body: dict[str, Any] = {
            "kind": "location",
            "threadId": thread_id,
            "latitude": float(latitude),
            "longitude": float(longitude),
            "name": name,
        }
        if address:
            body["address"] = address
        if coordinate_system:
            body["coordinateSystem"] = coordinate_system
        intent = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                                 timeout=_SEND_TIMEOUT)
        res = await self._wait(intent, lambda i: f"sends/{_id(i['id'])}", SEND_DONE, 120)
        _log_send_failure("location", thread_id, key, res)
        return res

    async def send_pat(
        self,
        thread_id: str,
        user_id: str,
        key: str,
        *,
        reference_message_id: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"kind": "pat", "threadId": thread_id, "userId": user_id}
        if reference_message_id:
            body["referenceMessageId"] = reference_message_id
        intent = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                                 timeout=_SEND_TIMEOUT)
        res = await self._wait(intent, lambda i: f"sends/{_id(i['id'])}", SEND_DONE, 120)
        _log_send_failure("pat", thread_id, key, res)
        return res

    async def send_group_note(
        self,
        thread_id: str,
        text: str,
        key: str,
        *,
        join_message_id: str | None = None,
        title: str | None = None,
        fmt: str | None = None,
        extra: str | None = None,
    ) -> dict:
        body: dict[str, Any] = {"kind": "group_note", "threadId": thread_id, "text": text}
        if join_message_id:
            body["joinMessageId"] = join_message_id
        else:
            if title is not None:
                body["title"] = title
            if fmt:
                body["format"] = fmt
            if extra:
                body["extra"] = extra
        intent = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                                 timeout=_SEND_TIMEOUT)
        res = await self._wait(intent, lambda i: f"sends/{_id(i['id'])}", SEND_DONE, 120)
        _log_send_failure("group_note", thread_id, key, res)
        return res

    async def forward_messages(
        self,
        destination: str,
        message_ids: list[str],
        mode: str,
        key: str,
        *,
        source_thread_id: str | None = None,
        title: str | None = None,
        note: str | None = None,
        timeout: float = 180.0,
    ) -> dict:
        """Forward 1..=100 stored messages (`mode`: `'separate'` or `'combine'`) via `POST /forwards`."""
        body: dict[str, Any] = {
            "destination": destination,
            "messageIds": list(message_ids),
            "mode": mode,
        }
        if source_thread_id:
            body["sourceThreadId"] = source_thread_id
        if title and mode == "combine":
            body["title"] = title
        if note:
            body["note"] = note
        op = await self._req("POST", self._a("forwards"), json=body, headers={"Idempotency-Key": key},
                             timeout=_SEND_TIMEOUT)
        res = await self._wait_operation(op, timeout)
        _log_send_failure(f"forward-{mode}", destination, key, res)
        return res

    async def upload_media(self, media: Media) -> dict:
        """Upload a local media file or byte buffer to the daemon (`POST /uploads`, `send` scope)."""
        return await self._upload_media(media)

    async def release_upload(self, upload_id: str) -> None:
        """Best-effort release of an unused staged upload (`DELETE /uploads/{id}`)."""
        uid = str(upload_id or "").strip()
        if not uid:
            return
        try:
            await self._req("DELETE", self._a(f"uploads/{_id(uid)}"))
        except Exception:
            pass

    async def _upload_media(self, media: Media) -> dict:
        timeout = httpx.Timeout(600.0, connect=15.0, pool=15.0)
        if media.path is not None:
            with open(media.path, "rb") as fp:
                files = {"file": (media.filename, fp, media.mime)}
                return await self._req("POST", self._a("uploads"), files=files, timeout=timeout)
        files = {"file": (media.filename, media.data, media.mime)}
        return await self._req("POST", self._a("uploads"), files=files, timeout=timeout)

    async def prepare_sticker(self, media: Media, key: str, *, fit: bool = True) -> dict:
        source = await self._upload_media(media)
        job = await self._req("POST", self._a("sticker-preparations"),
                              json={"sourceId": source["id"], "fit": fit, "trim": None},
                              headers={"Idempotency-Key": key}, timeout=_SEND_TIMEOUT)
        return await self._wait(
            job, lambda j: f"sticker-preparations/{_id(j['id'])}", JOB_DONE, 300,
            initial_delay=min(self._poll_initial_delay, 0.05), max_delay=0.8,
        )

    def _get_cached_prep(self, cache_key: tuple[str, str]) -> str | None:
        entry = self._sticker_preps.get(cache_key)
        if not entry:
            return None
        prep_id, expires_at = entry
        if time.monotonic() >= expires_at:
            self._sticker_preps.pop(cache_key, None)
            return None
        self._sticker_preps.move_to_end(cache_key)
        return prep_id

    def _put_cached_prep(self, cache_key: tuple[str, str], prep_id: str) -> None:
        self._sticker_preps[cache_key] = (prep_id, time.monotonic() + STICKER_PREP_TTL_SECONDS)
        self._sticker_preps.move_to_end(cache_key)
        while len(self._sticker_preps) > STICKER_PREP_MAX_ENTRIES:
            self._sticker_preps.popitem(last=False)

    async def send_sticker(
        self, thread_id: str, media: Media, key: str, quote_ref: dict | None = None,
    ) -> dict:
        cache_key = (self.account or "", media.sha256())
        prep_id = self._get_cached_prep(cache_key)
        used_cached = prep_id is not None
        if not prep_id:
            prep = await self.prepare_sticker(media, f"{key}-prep", fit=True)
            if prep.get("state") != "available":
                _log_send_failure("sticker-prep", media.filename, f"{key}-prep", prep)
                return prep
            prep_id = prep["id"]
            self._put_cached_prep(cache_key, prep_id)

        send_key = key
        for attempt in range(2):
            body: dict[str, Any] = {"kind": "sticker", "threadId": thread_id,
                                    "source": {"kind": "prepared", "preparationId": prep_id}}
            if quote_ref:
                body["quote"] = quote_ref
            stale = False
            res: dict = {}
            try:
                job = await self._req("POST", self._a("sends"), json=body,
                                      headers={"Idempotency-Key": send_key}, timeout=_SEND_TIMEOUT)
                res = await self._wait(job, lambda j: f"jobs/{_id(j['id'])}", JOB_DONE, 3600, max_delay=0.8)
                reason = res.get("reason") or (res.get("error") or {}).get("code")
                if res.get("state") == "failed" and reason in _EXPIRED_PREP_CODES:
                    stale = True
                else:
                    _log_send_failure("sticker", media.filename, send_key, res)
                    return res
            except WeChatError as e:
                if used_cached and attempt == 0 and e.code in _EXPIRED_PREP_CODES:
                    stale = True
                else:
                    raise
            if not (stale and used_cached and attempt == 0):
                _log_send_failure("sticker", media.filename, send_key, res)
                return res
            self._sticker_preps.pop(cache_key, None)
            prep = await self.prepare_sticker(media, f"{key}-reprep", fit=True)
            if prep.get("state") != "available":
                _log_send_failure("sticker-prep", media.filename, f"{key}-reprep", prep)
                return prep
            prep_id = prep["id"]
            self._put_cached_prep(cache_key, prep_id)
            used_cached = False
            send_key = f"{key}-retry"
        return {}

    async def send_media(
        self,
        thread_id: str,
        kind: str,
        media: Media,
        key: str,
        quote_ref: dict | None = None,
        *,
        source_id: str | None = None,
    ) -> dict:
        media_size = media.size
        t0 = time.monotonic()
        if source_id is None:
            source = await self._upload_media(media)
            effective_source_id = source["id"]
            t_upload = time.monotonic() - t0
        else:
            effective_source_id = source_id
            t_upload = 0.0
        body: dict[str, Any] = {
            "threadId": thread_id, "kind": kind, "sourceId": effective_source_id,
            "standardSourceId": None, "thumbnailSourceId": None,
            "playSeconds": None, "durationMs": None,
        }
        if kind == "image":
            body["imageQuality"] = "original"
        if kind == "video":
            body["videoQuality"] = "original"  # 720p playback copy plus the untouched original
        if quote_ref:
            body["quote"] = quote_ref
        t1 = time.monotonic()
        job = await self._req("POST", self._a("sends"), json=body, headers={"Idempotency-Key": key},
                              timeout=_SEND_TIMEOUT)
        res = await self._wait(job, lambda j: f"jobs/{_id(j['id'])}", JOB_DONE, 3600)
        t_send = time.monotonic() - t1
        if media_size >= LOG_MEDIA_MIN_BYTES:
            rate = (media_size / 1048576) / max(t_send, 0.001)
            log.info(
                "WeChat media send %s (%s, %.1f MiB): local_upload=%.2fs, wx_send=%.2fs (%.2f MiB/s), state=%s",
                media.filename, kind, media_size / 1048576, t_upload, t_send, rate, res.get("state"),
            )
        _log_send_failure(kind, media.filename, key, res)
        return res

    async def send_media_batch(
        self,
        thread_id: str,
        items: list[tuple[str, Media]],
        key: str,
        *,
        as_set: bool | None = None,
        quote_ref: dict | None = None,
        source_ids: list[str] | None = None,
        timeout: float = 3600,
    ) -> dict:
        """Send 2..99 images/videos sequentially via `POST /sends` (`kind="media_batch"`, agent-wechat >= 4.8.0).

        When `as_set` is True (or omitted for >= 3 items), WeChat displays the items merged as one set.
        `asSet` requires at least 3 items on the daemon; 2-item batches are always sent with `asSet=False`.
        An optional `quote_ref` attaches the reply reference to the first item (agent-wechat >= 4.9.0).
        """
        if not (MEDIA_BATCH_MIN_ITEMS <= len(items) <= MEDIA_BATCH_MAX_ITEMS):
            raise ValueError(
                f"media_batch requires {MEDIA_BATCH_MIN_ITEMS}..{MEDIA_BATCH_MAX_ITEMS} items, got {len(items)}"
            )
        for kind, _ in items:
            if kind not in ("image", "video"):
                raise ValueError(f"media_batch only supports 'image' and 'video', got {kind!r}")
        if source_ids is not None and len(source_ids) != len(items):
            raise ValueError(f"source_ids length ({len(source_ids)}) must match items length ({len(items)})")
        want_set = (len(items) >= MEDIA_BATCH_SET_MIN_ITEMS) if as_set is None else (
            bool(as_set) and len(items) >= MEDIA_BATCH_SET_MIN_ITEMS
        )
        t0 = time.monotonic()
        total_bytes = sum(m.size for _, m in items)
        req_items: list[dict[str, Any]] = []
        for idx, (kind, media) in enumerate(items):
            sid = source_ids[idx] if source_ids is not None else (await self._upload_media(media))["id"]
            entry: dict[str, Any] = {"kind": kind, "sourceId": sid}
            if kind == "image":
                entry["imageQuality"] = "original"
            else:
                entry["videoQuality"] = "original"
            req_items.append(entry)
        t_upload = 0.0 if source_ids is not None else (time.monotonic() - t0)
        body: dict[str, Any] = {
            "kind": "media_batch",
            "threadId": thread_id,
            "asSet": want_set,
            "items": req_items,
        }
        if quote_ref:
            body["quote"] = quote_ref
        t1 = time.monotonic()
        job = await self._req(
            "POST", self._a("sends"), json=body, headers={"Idempotency-Key": key}, timeout=_SEND_TIMEOUT,
        )
        res = await self._wait(job, lambda j: f"media-jobs/{_id(j['id'])}", JOB_DONE, timeout)
        t_send = time.monotonic() - t1
        if total_bytes >= LOG_MEDIA_MIN_BYTES:
            rate = (total_bytes / 1048576) / max(t_send, 0.001)
            log.info(
                "WeChat media_batch (%d items, asSet=%s, %.1f MiB): local_upload=%.2fs, wx_send=%.2fs (%.2f MiB/s), state=%s",
                len(items), want_set, total_bytes / 1048576, t_upload, t_send, rate, res.get("state"),
            )
        if res.get("state") not in ("accepted", "completed", "succeeded"):
            _log_send_failure("media_batch", f"{len(items)} items", key, res)
        return res

    async def media_job(self, job_id: str) -> dict:
        """Read the state of a media job (`GET /media-jobs/{id}`)."""
        res = await self._req("GET", self._a(f"media-jobs/{_id(job_id)}"))
        return res if isinstance(res, dict) else {}

    async def retry_media_job(self, job_id: str, *, wait: bool = True, timeout: float = 3600) -> dict:
        """Retry retryable failed/cancelled items of a media job (`POST /media-jobs/{id}/retry`)."""
        job = await self._req(
            "POST", self._a(f"media-jobs/{_id(job_id)}/retry"), json={}, timeout=_SEND_TIMEOUT,
        )
        if not isinstance(job, dict):
            return {}
        if wait and job.get("id") and job.get("state") not in JOB_DONE:
            job = await self._wait(job, lambda j: f"media-jobs/{_id(j['id'])}", JOB_DONE, timeout)
        return job

    async def recall_message(self, message_id: str, server_id: str, key: str) -> dict:
        op = await self._req("POST", self._a(f"messages/{_id(message_id)}/recall"),
                             json={"serverId": str(server_id)}, headers={"Idempotency-Key": key})
        done = {"succeeded", "completed", "failed", "expired", "rejected", "cancelled", "needs_review"}
        if isinstance(op, dict) and op.get("id") and op.get("state") not in done:
            op = await self._wait(op, lambda o: f"operations/{_id(o['id'])}", done, self._recall_timeout)
        return op if isinstance(op, dict) else {}

    async def transcribe_voice(self, message_id: str, *, timeout: float = 90.0) -> dict:
        """Transcribe a voice message using WeChat's built-in transcription (agent-wechat >= 4.15.0).

        Takes no Idempotency-Key: repeating the request returns the saved transcript without contacting WeChat.
        """
        res = await self._req(
            "POST",
            self._a(f"messages/{_id(message_id)}/transcript"),
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def translate_message(self, message_id: str, to: str = "zh_CN", *, timeout: float = 30.0) -> dict:
        """Translate a text, quote reply text, or transcribed voice message via WeChat (agent-wechat >= 4.15.0 #1441).

        Takes no Idempotency-Key: repeating with the same language returns the saved translation without contacting WeChat.
        """
        res = await self._req(
            "POST",
            self._a(f"messages/{_id(message_id)}/translation"),
            json={"to": to},
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def clear_message_translation(self, message_id: str, *, timeout: float = 15.0) -> dict:
        """Remove the saved translation of a WeChat message (agent-wechat >= 4.15.0 #1441).

        Takes no Idempotency-Key: removing when none is saved succeeds cleanly.
        """
        res = await self._req(
            "DELETE",
            self._a(f"messages/{_id(message_id)}/translation"),
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def _wait(self, item: dict, path, done: set[str], timeout: float, *,
                    initial_delay: float | None = None, max_delay: float = 2.0) -> dict:
        loop = asyncio.get_running_loop()
        start_delay = self._poll_initial_delay if initial_delay is None else max(0.0, float(initial_delay))
        deadline, delay = loop.time() + timeout, start_delay
        while item.get("state") not in done and loop.time() < deadline:
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, max_delay) if delay > 0 else 0.0
            item = await self._req("GET", self._a(path(item)))
        return item

    # --- receiving media ----------------------------------------------------
    async def _start_media_transfer_at(self, path: str, label: str, payload: dict[str, Any]) -> dict:
        """Start a media transfer job at `path`, retrying transient 503 media_queue_full responses."""
        delays = self._read_retry_delays
        for attempt in range(len(delays) + 1):
            try:
                return await self._req("POST", path, json=payload)
            except WeChatError as e:
                if attempt >= len(delays) or not (e.status == 503 and e.code == "media_queue_full"):
                    raise
                delay = delays[attempt]
                log.warning(
                    "WeChat %s hit 503 media_queue_full; retrying in %.1fs (%d/%d)",
                    label, delay, attempt + 1, len(delays),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _ensure_media_asset(
        self,
        *,
        fetch_assets: Callable[[], Awaitable[list[dict]]],
        start_transfer: Callable[[dict[str, Any]], Awaitable[dict]],
        job_path_fn: Callable[[dict], str],
        eligible: Callable[[dict], bool],
        variant_order: tuple[str, ...],
        max_bytes: int,
        fallback_quality: str,
        diag_label: str,
        retry_log_label: str,
        extra_payload: dict[str, Any] | None = None,
        pick_fallback: Callable[[list[dict]], dict | None] | None = None,
        empty_eligible_result: Any = _NO_EARLY_RETURN,
        cancelled_reason: str = "media_cancelled",
        expired_reason: str = "media_expired",
        unsupported_reason: str = "unsupported_media",
        check_actual_variant: bool = False,
    ) -> dict | str | None:
        """Shared asset-selection, variant-fallback, and transfer-job wait core."""
        base_payload = dict(extra_payload) if extra_payload else {}

        async def transfer_and_refresh(payload: dict[str, Any], match_fn) -> tuple[dict, list[dict]]:
            job = await start_transfer(payload)
            job = await self._wait(job, job_path_fn, JOB_DONE, 300)
            refreshed = await fetch_assets()
            if any(a.get("state") == "available" and match_fn(a) for a in refreshed):
                return job, refreshed
            reason = job.get("reason")
            transient = job.get("state") == "failed" and (
                reason in _TRANSIENT_MEDIA_JOB_REASONS or job.get("retryable") is True
            )
            renewable = job.get("retryable") is True or any(
                match_fn(a) and a.get("state") == "failed" and a.get("retryable") is True
                for a in refreshed
            )
            if transient and renewable and self._read_retry_delays:
                delay = self._read_retry_delays[0]
                log.warning(
                    f"WeChat {retry_log_label} failed transiently (%s); retrying once in %.1fs",
                    job.get("id"), reason or "failed", delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                job = await start_transfer(payload)
                job = await self._wait(job, job_path_fn, JOB_DONE, 300)
                refreshed = await fetch_assets()
            return job, refreshed

        def _default_pick(cur_items: list[dict]) -> dict | None:
            for a in cur_items:
                if eligible(a) and a.get("state") == "available" and (a.get("byteLength") or 0) <= max_bytes:
                    return a
            return None

        picker = pick_fallback or _default_pick

        items = await fetch_assets()
        if empty_eligible_result is not _NO_EARLY_RETURN and not any(eligible(a) for a in items):
            return empty_eligible_result

        asset: dict | None = None
        last_job: dict = {}
        if variant_order and items:
            # Prefer full-resolution `original` for images, playable `normal` WAV for voice,
            # and actual video variants over cached thumbnails:
            # `agent-wechat` may already hold a cached thumbnail/preview while the full media is `not_cached`.
            for variant in variant_order:
                cands = [
                    a for a in items
                    if eligible(a) and (a.get("actualVariant") or a.get("variant")) == variant
                ]
                if not cands:
                    continue
                avail = [
                    a for a in cands
                    if a.get("state") == "available"
                    and (not check_actual_variant or a.get("actualVariant") in (None, a.get("variant"), variant))
                    and (a.get("byteLength") or 0) <= max_bytes
                ]
                if avail:
                    asset = avail[0]
                    break
                fetchable = [
                    a for a in cands
                    if _asset_can_fetch(a) and (a.get("advertisedByteLength") or 0) <= max_bytes
                ]
                if not fetchable:
                    continue
                cand = fetchable[0]
                cand_id = cand.get("id")
                last_job, items = await transfer_and_refresh(
                    {**base_payload, "assetId": cand_id, "quality": variant},
                    lambda a, cid=cand_id, v=variant: eligible(a) and (
                        a.get("id") == cid or (a.get("actualVariant") or a.get("variant")) == v
                    ),
                )
                avail = [
                    a for a in items
                    if eligible(a)
                    and (a.get("id") == cand_id or (a.get("actualVariant") or a.get("variant")) == variant)
                    and a.get("state") == "available"
                    and (a.get("byteLength") or 0) <= max_bytes
                ]
                if avail:
                    asset = avail[0]
                    break
                _log_media_download_failure(diag_label, last_job)

        if not asset:
            asset = picker(items)
        if not asset:
            eligible_items = [a for a in items if eligible(a)]
            states = {a.get("state") for a in eligible_items}
            if eligible_items and not any(_asset_can_fetch(a) for a in eligible_items):
                reasons = [a["reason"] for a in eligible_items if a.get("reason")]
                if reasons:
                    return reasons[0]
                if "cancelled" in states:
                    return cancelled_reason
                if "expired" in states:
                    return expired_reason
                return "下载失败" if "failed" in states else unsupported_reason
            big = [
                a for a in eligible_items
                if (a.get("advertisedByteLength") or 0) > max_bytes or (a.get("byteLength") or 0) > max_bytes
            ]
            if eligible_items and len(big) == len(eligible_items):
                return "文件太大"
            if last_job:
                reason = last_job.get("reason") or last_job.get("state")
                return reason if reason and reason != "available" else "下载失败"
            job, items = await transfer_and_refresh(
                {**base_payload, "assetId": None, "quality": fallback_quality},
                eligible,
            )
            asset = picker(items)
            if not asset:
                _log_media_download_failure(diag_label, job)
                reason = job.get("reason") or job.get("state")
                return reason if reason and reason != "available" else "下载失败"

        if (asset.get("byteLength") or 0) > max_bytes:
            return "文件太大"
        return asset

    async def _stream_asset_to_media(
        self,
        asset: dict,
        max_bytes: int,
        *,
        raw_wxgf: bool = False,
        preview_only: bool = False,
        fallback_filename: str = "",
        default_stem: str = "",
        video_octet_fallback: bool = False,
    ) -> Media | str:
        """Stream an available `MediaAsset` into a `Media` object, handling wxgf preview substitution."""
        mime = (asset.get("contentType") or "application/octet-stream").split(";")[0].strip().lower()
        params: dict[str, str] = {}
        if mime == "image/x-wxgf" and not raw_wxgf:
            preview = asset.get("preview")
            preview_ct = (
                (preview.get("contentType") or "").split(";")[0].strip().lower()
                if isinstance(preview, dict) else ""
            )
            if preview_ct and preview_ct != "image/x-wxgf":
                # WeChat's own image format: use the JPEG/PNG preview (its first frame only)
                params = {"representation": "preview"}
                mime = preview_ct
            elif preview_only:
                return "wxgf_decoder_unavailable"
        try:
            sink, headers = await self._stream_content(
                self._a(f"media/{_id(asset['id'])}/content"), params, max_bytes, MEDIA_SPILL_BYTES,
            )
        except _MediaTooLarge:
            return "文件太大"
        if not params and mime == "application/octet-stream":
            hdr_ct = headers.get("content-type", "").split(";")[0].strip().lower()
            if hdr_ct and hdr_ct != "application/octet-stream":
                mime = hdr_ct
            elif video_octet_fallback:
                mime = "video/mp4"
        name = asset.get("filename") or fallback_filename or f"{default_stem}{_ext(mime)}"
        if params:
            name = name.rsplit(".", 1)[0] + _ext(mime)
        return sink.finish(mime, name)

    async def _start_media_transfer(self, mid: str, payload: dict) -> dict:
        """Start a media transfer job, retrying transient 503 media_queue_full responses."""
        return await self._start_media_transfer_at(
            self._a(f"messages/{_id(mid)}/media-transfers"),
            f"media transfer for {mid}",
            payload,
        )

    async def message_media(self, message_id: str) -> list[dict]:
        """List downloadable attachment descriptors for a stored message (`GET /messages/{id}/media`)."""
        data = await self._req("GET", self._a(f"messages/{_id(message_id)}/media"))
        return data.get("items", []) if isinstance(data, dict) else []

    async def download_channels_video(self, message: dict, max_bytes: int) -> Media | str | None:
        """Fetch a Channels card's playable video if present, returning None when none is offered."""
        return await self._download_media(message, max_bytes, channels=True)

    async def download_media(self, message: dict, max_bytes: int, *, raw_wxgf: bool = False,
                             preview_only: bool = False) -> Media | str:
        """Fetch the best available copy of a message attachment, or return a reason string.

        WeChat's own HEVC "wxgf" images are swapped for agent-wechat's still JPEG/PNG preview unless
        `raw_wxgf` asks for the original bytes (animated stickers keep their frames only there).
        When `preview_only` is True and a wxgf asset has no usable preview, return
        `"wxgf_decoder_unavailable"` without streaming the raw wxgf bytes."""
        res = await self._download_media(message, max_bytes, channels=False, raw_wxgf=raw_wxgf,
                                         preview_only=preview_only)
        if res is None:
            raise RuntimeError("Message media download returned None")
        return res

    async def _download_media(self, message: dict, max_bytes: int, *, channels: bool,
                              raw_wxgf: bool = False, preview_only: bool = False) -> Media | str | None:
        mid = message["id"]
        mtype = VIDEO if channels else (STICKER if is_sticker_message(message) else message["type"])
        quality = "normal" if mtype in (VOICE, VIDEO) else "best"

        def eligible(a: dict) -> bool:
            if channels and a.get("kind") != "video":
                return False
            return _eligible_asset(a, mtype)

        variant_order = (
            ("original", "standard", "thumbnail") if mtype == IMAGE
            else ("normal", "original") if mtype == VIDEO
            else ("normal",) if mtype == VOICE
            else ()
        )
        asset = await self._ensure_media_asset(
            fetch_assets=lambda: self.message_media(mid),
            start_transfer=lambda payload: self._start_media_transfer(mid, payload),
            job_path_fn=lambda j: f"jobs/{_id(j['id'])}",
            eligible=eligible,
            variant_order=variant_order,
            max_bytes=max_bytes,
            fallback_quality=quality,
            diag_label=mid,
            retry_log_label=f"media download job %s for {mid}",
            extra_payload={"messageId": mid},
            pick_fallback=lambda cur_items: _pick([a for a in cur_items if eligible(a)], mtype),
            empty_eligible_result=None if channels else _NO_EARLY_RETURN,
            cancelled_reason="voice_cancelled" if mtype == VOICE else "media_cancelled",
            expired_reason="已过期",
            unsupported_reason="不支持",
        )
        if not isinstance(asset, dict):
            return asset
        fname = (asset.get("filename") or "").lower()
        return await self._stream_asset_to_media(
            asset,
            max_bytes,
            raw_wxgf=raw_wxgf,
            preview_only=preview_only,
            default_stem=mid[-12:],
            video_octet_fallback=(mtype == VIDEO and (fname.endswith(".mp4") or "." not in fname)),
        )

    async def chat_history_item_media(self, message_id: str, item_id: str) -> list[dict]:
        """List downloadable attachment copies for one item inside a forwarded chat history (v4.0.0+)."""
        data = await self._req("GET", self._a(f"messages/{_id(message_id)}/items/{_id(item_id)}/media"))
        return data.get("items", []) if isinstance(data, dict) else []

    async def _start_chat_history_item_media_transfer(self, mid: str, item_id: str, payload: dict) -> dict:
        """Start a chat-history item media transfer job, retrying transient 503 media_queue_full responses."""
        return await self._start_media_transfer_at(
            self._a(f"messages/{_id(mid)}/items/{_id(item_id)}/media-transfers"),
            f"chat-history item media transfer for {mid}/{item_id}",
            payload,
        )

    async def download_chat_history_item_media(
        self,
        message_id: str,
        item_id: str,
        item_kind: str,
        max_bytes: int,
        *,
        thumbnail: bool = False,
        raw_wxgf: bool = False,
        preview_only: bool = False,
        fallback_filename: str = "",
    ) -> Media | str:
        """Fetch an image, video, file, or thumbnail inside a forwarded chat history (`chatHistory` item)."""
        kind = (item_kind or "").strip().lower()
        variant_order = (
            ("thumbnail", "standard", "original") if (thumbnail and kind == "image")
            else ("thumbnail",) if thumbnail
            else ("original", "standard", "thumbnail") if kind == "image"
            else ("normal", "original") if kind == "video"
            else ("original",) if kind == "file"
            else ()
        )
        asset = await self._ensure_media_asset(
            fetch_assets=lambda: self.chat_history_item_media(message_id, item_id),
            start_transfer=lambda payload: self._start_chat_history_item_media_transfer(message_id, item_id, payload),
            job_path_fn=lambda j: f"media-jobs/{_id(j['id'])}",
            eligible=lambda a: _item_asset_eligible(a, kind, thumbnail=thumbnail),
            variant_order=variant_order,
            max_bytes=max_bytes,
            fallback_quality="thumbnail" if thumbnail else ("normal" if kind == "video" else "best"),
            diag_label=f"{message_id}/{item_id}",
            retry_log_label=f"chat-history item media job %s for {message_id}/{item_id}",
            extra_payload={"messageId": message_id},
            empty_eligible_result="unsupported_media",
        )
        if not isinstance(asset, dict):
            if not isinstance(asset, str):
                raise RuntimeError(f"Expected asset dict or error code string, got {type(asset).__name__}")
            return asset
        return await self._stream_asset_to_media(
            asset,
            max_bytes,
            raw_wxgf=raw_wxgf,
            preview_only=preview_only,
            fallback_filename=fallback_filename,
            default_stem=f"{message_id[-12:]}-{item_id}",
            video_octet_fallback=(kind == "video" and not thumbnail),
        )

    async def download_link_thumbnail(self, message: dict, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        """Fetch a shared link's thumbnail image bytes when available, or return None."""
        mid = message["id"]
        try:
            items = (await self._req("GET", self._a(f"messages/{_id(mid)}/media"))).get("items", [])
        except (WeChatError, httpx.HTTPError):
            return None
        cands = [
            a for a in items
            if a.get("kind") in (None, "image")
            and (a.get("actualVariant") or a.get("variant")) in ("thumbnail", None)
        ]
        if not cands:
            cands = [a for a in items if a.get("kind") == "image"]
        if not cands:
            return None

        def _usable(a: dict) -> bool:
            return a.get("state") == "available" and (a.get("byteLength") or 0) <= max_bytes

        asset = next((a for a in cands if _usable(a)), None)
        if not asset:
            fetchable = [
                a for a in cands
                if _asset_can_fetch(a) and (a.get("advertisedByteLength") or 0) <= max_bytes
            ]
            if not fetchable:
                return None
            cand = fetchable[0]
            try:
                job = await self._start_media_transfer(
                    mid, {"messageId": mid, "assetId": cand.get("id"), "quality": cand.get("variant") or "thumbnail"},
                )
                await self._wait(job, lambda j: f"jobs/{_id(j['id'])}", JOB_DONE, 20)
                items = (await self._req("GET", self._a(f"messages/{_id(mid)}/media"))).get("items", [])
            except (WeChatError, httpx.HTTPError):
                return None
            asset = next(
                (a for a in items if a.get("id") == cand.get("id") and _usable(a)),
                None,
            ) or next(
                (a for a in items if a.get("kind") in (None, "image") and _usable(a)),
                None,
            )
        if not asset:
            return None
        mime = (asset.get("contentType") or "").split(";")[0].strip().lower()
        params = {}
        if mime == "image/x-wxgf":
            preview = asset.get("preview")
            preview_ct = (
                (preview.get("contentType") or "").split(";")[0].strip().lower()
                if isinstance(preview, dict)
                else ""
            )
            if not preview_ct or preview_ct == "image/x-wxgf":
                return None
            params = {"representation": "preview"}
            mime = preview_ct
        if mime and not mime.startswith("image/"):
            return None
        try:
            r = await self._req("GET", self._a(f"media/{_id(asset['id'])}/content"), params=params, raw=True)
        except (WeChatError, httpx.HTTPError):
            return None
        return r.content or None


def _log_send_failure(kind: str, label: str, key: str, res: Any) -> None:
    """Log structured non-secret job/send diagnostics whenever a WeChat send does not succeed."""
    if not isinstance(res, dict) or res.get("state") in SEND_OK:
        return
    parts: list[str] = []
    if job_id := res.get("id"):
        parts.append(f"id={job_id}")
    if key:
        parts.append(f"key={key}")
    parts.append(f"state={res.get('state')}")
    if phase := res.get("phase"):
        parts.append(f"phase={phase}")
    err = res.get("error") if isinstance(res.get("error"), dict) else None
    res_obj = res.get("result") if isinstance(res.get("result"), dict) else None
    reason = res.get("reason") or res.get("errorCode") or (err.get("code") if err else None)
    if reason:
        parts.append(f"reason={reason}")
    service_stage = res.get("serviceStage") or (res_obj.get("serviceStage") if res_obj else None)
    if service_stage:
        parts.append(f"serviceStage={service_stage}")
    service_code = res.get("serviceCode")
    if service_code is None and res_obj is not None:
        service_code = res_obj.get("serviceCode")
    if service_code is not None:
        parts.append(f"serviceCode={service_code}")
    if (retryable := res.get("retryable")) is not None:
        parts.append(f"retryable={retryable}")
    if (attempts := res.get("attempts")) is not None:
        parts.append(f"attempts={attempts}")
    completed = res.get("completedBytes")
    total = res.get("totalBytes")
    if completed is not None or total is not None:
        parts.append(f"bytes={completed}/{total}")
    if err:
        parts.append(f"error={json.dumps(err, ensure_ascii=False, separators=(',', ':'))}")
    if result := res.get("result"):
        parts.append(f"result={json.dumps(result, ensure_ascii=False, separators=(',', ':'))}")
    log.warning("WeChat %s send failed (%s): %s", kind, label, ", ".join(parts))


def _log_media_download_failure(mid: str, job: dict) -> None:
    """Log non-secret media download failure diagnostics attached by agent-wechat."""
    if not isinstance(job, dict):
        return
    res = job.get("result") if isinstance(job.get("result"), dict) else {}
    parts: list[str] = []
    if reason := job.get("reason"):
        parts.append(f"reason={reason}")
    service_stage = job.get("serviceStage") or res.get("serviceStage")
    if service_stage:
        parts.append(f"serviceStage={service_stage}")
    service_code = job.get("serviceCode")
    if service_code is None:
        service_code = res.get("serviceCode")
    if service_code is not None:
        parts.append(f"serviceCode={service_code}")
    has_diag = bool(service_stage or service_code is not None)
    for key in (
        "failureCodes",
        "profileFailure",
        "cdnDownloadFailure",
        "channelsDownloadFailure",
        "voiceDownloadFailure",
    ):
        val = res.get(key)
        if val:
            has_diag = True
            parts.append(f"{key}={json.dumps(val, ensure_ascii=False, separators=(',', ':'))}")
    if has_diag:
        log.info("WeChat media download failure diagnostics for %s: %s", mid, ", ".join(parts))


def _range_start(content_range: str | None) -> int | None:
    m = re.match(r"^\s*bytes\s+(\d+)-\d+/(?:\d+|\*)\s*$", content_range or "")
    return int(m.group(1)) if m else None


def _response_error(r: httpx.Response) -> WeChatError:
    code, retryable = "request_failed", r.status_code >= 500
    try:
        err = r.json().get("error", {})
        code = err.get("code", code)
        retryable = err.get("retryable", retryable)
    except Exception:
        pass
    return WeChatError(r.status_code, code, retryable)


def _item_asset_eligible(asset: dict, kind: str, *, thumbnail: bool) -> bool:
    """Eligibility filter shared by favorite items and forwarded chat-history items."""
    variant = asset.get("actualVariant") or asset.get("variant")
    ct = (asset.get("contentType") or "").split(";")[0].strip().lower()
    if thumbnail:
        if kind == "video":
            return variant == "thumbnail"
        if kind == "image":
            return variant in ("thumbnail", "standard", "original", None)
        return False
    if kind == "video":
        return variant != "thumbnail" and not ct.startswith("image/")
    return True


def _eligible_asset(asset: dict, mtype: int) -> bool:
    """Reject preview thumbnails/images when downloading a video or voice message."""
    variant = asset.get("actualVariant") or asset.get("variant")
    kind = asset.get("kind")
    ct = (asset.get("contentType") or "").split(";")[0].strip().lower()
    if mtype == VIDEO:
        if variant == "thumbnail" or (kind is not None and kind != "video") or ct.startswith("image/"):
            return False
    elif mtype == VOICE:
        # agent-wechat exposes MediaKind::Voice as "voice" (with "normal" audio/wav and "encoded" audio/silk).
        if (
            variant in ("thumbnail", "encoded")
            or (kind is not None and kind not in ("voice", "audio"))
            or ct.startswith("image/")
            or ct == "audio/silk"
        ):
            return False
    return True


def _pick(assets: list[dict], mtype: int) -> dict | None:
    order = ["normal"] if mtype == VOICE else ["normal", "original"] if mtype == VIDEO else \
        ["original", "standard", "thumbnail", "encoded", "normal"]
    ok = [a for a in assets if a.get("state") == "available" and _eligible_asset(a, mtype)]
    ok.sort(key=lambda a: order.index(v) if (v := a.get("actualVariant") or a.get("variant")) in order else 99)
    return ok[0] if ok else None


def select_streamable_video_asset(
    items: list[dict],
    max_bytes: int,
    *,
    variant_order: tuple[str, ...] = ("original", "normal"),
) -> dict | str | None:
    """Pick a video `MediaAsset` streamable via `GET/HEAD /media/{id}/content` on agent-wechat >= 4.6.0.

    Prefers already-cached (`state == "available"`) assets over uncached streamable ones so local
    verified copies are served straight from disk without CDN traffic. Returns a `MediaAsset` dict,
    a machine-readable/Chinese terminal error string, or `None` when callers should fall back to
    an explicit media-transfer job.
    """
    def _is_video_asset(a: dict) -> bool:
        variant = a.get("actualVariant") or a.get("variant")
        kind = a.get("kind")
        ct = (a.get("contentType") or "").split(";")[0].strip().lower()
        return variant != "thumbnail" and (kind is None or kind == "video") and not ct.startswith("image/")

    video_items = [a for a in items if isinstance(a, dict) and _is_video_asset(a)]
    if not video_items:
        return "unsupported_media"

    def _within_size(a: dict) -> bool:
        return (a.get("byteLength") or 0) <= max_bytes and (a.get("advertisedByteLength") or 0) <= max_bytes

    def _streamable(a: dict) -> bool:
        return bool(a.get("id")) and (a.get("state") == "available" or _asset_can_fetch(a))

    # 1) Prefer already-cached copies first, in variant order, then any other cached video asset.
    cached = [a for a in video_items if a.get("state") == "available" and a.get("id") and _within_size(a)]
    for v in variant_order:
        for a in cached:
            if (a.get("actualVariant") or a.get("variant")) == v:
                return a
    if cached:
        return cached[0]

    # 2) Otherwise pick an uncached streamable video asset in variant order.
    streamable = [a for a in video_items if _streamable(a) and _within_size(a)]
    for v in variant_order:
        for a in streamable:
            if (a.get("actualVariant") or a.get("variant")) == v:
                return a
    if streamable:
        return streamable[0]

    # 3) Classify terminal failure reasons without starting a futile transfer job.
    big = [
        a for a in video_items
        if (a.get("advertisedByteLength") or 0) > max_bytes or (a.get("byteLength") or 0) > max_bytes
    ]
    if len(big) == len(video_items):
        return "文件太大"
    states = {a.get("state") for a in video_items}
    if not any(a.get("state") == "available" or _asset_can_fetch(a) for a in video_items):
        reasons = [a["reason"] for a in video_items if a.get("reason")]
        if reasons:
            return reasons[0]
        if "cancelled" in states:
            return "media_cancelled"
        if "expired" in states:
            return "media_expired"
        return "下载失败" if "failed" in states else "unsupported_media"
    return None


def _ext(mime: str) -> str:
    return {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
            "video/mp4": ".mp4", "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
            "audio/amr": ".amr", "audio/silk": ".silk", "audio/wav": ".wav", "image/x-wxgf": ".wxgf"}.get(mime, ".bin")


async def _read_http_error(reader: asyncio.StreamReader, headers: dict[str, str], status: int) -> WeChatError:
    code, retryable = "request_failed", status >= 500
    raw = b""
    try:
        if cl := headers.get("content-length"):
            n = min(int(cl), 65536)
            if n > 0:
                raw = await asyncio.wait_for(reader.readexactly(n), timeout=1.0)
        else:
            raw = await asyncio.wait_for(reader.read(4096), timeout=0.3)
    except Exception:
        pass
    if raw:
        try:
            err = json.loads(raw).get("error", {})
            code = err.get("code", code)
            retryable = err.get("retryable", retryable)
        except Exception:
            pass
    return WeChatError(status, code, retryable)


def _ws_mask(payload: bytes, mask: bytes) -> bytes:
    """XOR `payload` with the repeating 4-byte WebSocket `mask` (fast path for audio-rate traffic)."""
    n = len(payload)
    if not n:
        return b""
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "little") ^ int.from_bytes(key, "little")).to_bytes(n, "little")


class _BoundedMediaQueue:
    """Queue for CallsSocket that bounds binary media frames while protecting audio & keyframes."""

    def __init__(self, max_media_frames: int = _WS_MAX_QUEUED_MEDIA_FRAMES):
        self._max_media_frames = max(1, int(max_media_frames))
        self._items: deque[tuple[dict | Exception | None, bool]] = deque()
        self._media_count = 0
        self.dropped_media_frames = 0
        self._pending_discontinuity_tracks: set[int] = set()
        self._non_empty = asyncio.Event()

    def qsize(self) -> int:
        return len(self._items)

    @property
    def media_count(self) -> int:
        return self._media_count

    def _select_eviction_index(self) -> int | None:
        """Prefer evicting oldest non-keyframe video, then oldest video keyframe, and audio only as last resort."""
        first_video_kf: int | None = None
        first_audio: int | None = None
        for idx, (entry, entry_is_media) in enumerate(self._items):
            if not entry_is_media:
                continue
            if isinstance(entry, dict) and entry.get("type") == "video.frame":
                if not (int(entry.get("flags") or 0) & 0x01):
                    return idx
                if first_video_kf is None:
                    first_video_kf = idx
            elif first_audio is None:
                first_audio = idx
        if first_video_kf is not None:
            return first_video_kf
        return first_audio

    def _mark_video_discontinuity_from(self, start_idx: int, track_id: int) -> None:
        for idx in range(start_idx, len(self._items)):
            entry, entry_is_media = self._items[idx]
            if (
                entry_is_media
                and isinstance(entry, dict)
                and entry.get("type") == "video.frame"
                and int(entry.get("trackId") or 0) == track_id
            ):
                entry["discontinuity"] = True
                return
        self._pending_discontinuity_tracks.add(track_id)

    def put_nowait(self, item: dict | Exception | None, *, is_media: bool = False) -> None:
        if is_media:
            while self._media_count >= self._max_media_frames:
                drop_idx = self._select_eviction_index()
                if drop_idx is None:
                    break
                dropped_item, _ = self._items[drop_idx]
                del self._items[drop_idx]
                self._media_count -= 1
                self.dropped_media_frames += 1
                if isinstance(dropped_item, dict) and dropped_item.get("type") == "video.frame":
                    if int(dropped_item.get("kind") or 0) in (WXCM_KIND_H264, WXCM_KIND_H265):
                        self._mark_video_discontinuity_from(drop_idx, int(dropped_item.get("trackId") or 0))
            if (
                self._pending_discontinuity_tracks
                and isinstance(item, dict)
                and item.get("type") == "video.frame"
            ):
                tid = int(item.get("trackId") or 0)
                if tid in self._pending_discontinuity_tracks:
                    self._pending_discontinuity_tracks.discard(tid)
                    item["discontinuity"] = True
            self._media_count += 1
        self._items.append((item, is_media))
        self._non_empty.set()

    async def put(self, item: dict | Exception | None, *, is_media: bool = False) -> None:
        self.put_nowait(item, is_media=is_media)

    async def get(self) -> dict | Exception | None:
        while not self._items:
            self._non_empty.clear()
            await self._non_empty.wait()
        item, is_media = self._items.popleft()
        if is_media:
            self._media_count -= 1
        if not self._items:
            self._non_empty.clear()
        return item


class CallsSocket:
    """Minimal RFC 6455 WebSocket client for the calls control socket and a call's media socket."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *,
                 idle_ping_seconds: float = _WS_IDLE_PING_SECONDS,
                 pong_timeout_seconds: float = _WS_PONG_TIMEOUT_SECONDS,
                 max_media_frames: int = _WS_MAX_QUEUED_MEDIA_FRAMES):
        self.reader = reader
        self.writer = writer
        self.idle_ping_seconds = idle_ping_seconds
        self.pong_timeout_seconds = pong_timeout_seconds
        self._write_lock = asyncio.Lock()
        self._pending_cmds: dict[str, asyncio.Future[dict]] = {}
        self._queue = _BoundedMediaQueue(max_media_frames=max_media_frames)
        self._reader_task: asyncio.Task | None = None
        self._closed = False
        self._closing = False
        self._close_sent = False
        self._writer_closed = False
        self.protocol_version: int = WXCM_VERSION

    @property
    def closed(self) -> bool:
        return self._closed or self._closing

    def write_buffer_size(self) -> int:
        tr = getattr(self.writer, "transport", None)
        if tr is not None and hasattr(tr, "get_write_buffer_size"):
            return int(tr.get_write_buffer_size())
        return 0

    @classmethod
    async def connect(cls, url: str, token: str, timeout: float = 10.0) -> CallsSocket:
        u = urlsplit(url)
        use_ssl = u.scheme in ("https", "wss")
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if use_ssl else 80)
        host_fmt = f"[{host}]" if ":" in host else host
        host_hdr = f"{host_fmt}:{u.port}" if u.port else host_fmt
        target = (u.path or "/") + (f"?{u.query}" if u.query else "")

        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=use_ssl), timeout=timeout)
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n"
            "\r\n"
        ).encode("utf-8")
        try:
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
            lines = head[:-4].decode("latin-1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2 or not parts[1].isdigit():
                raise WeChatError(502, "invalid_websocket_response", True)
            status = int(parts[1])
            headers = {k.strip().lower(): v.strip() for line in lines[1:] if ":" in line
                       for k, _, v in [line.partition(":")]}
            if status != 101:
                raise await _read_http_error(reader, headers, status)
            expected = base64.b64encode(hashlib.sha1((sec_key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            if headers.get("sec-websocket-accept") != expected:
                raise WeChatError(502, "invalid_websocket_handshake", True)
            return cls(reader, writer)
        except Exception:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise WeChatError(503, "closed", True)
        n = len(payload)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", n))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", n))
        mask = os.urandom(4)
        head.extend(mask)
        masked = _ws_mask(payload, mask)
        async with self._write_lock:
            self.writer.write(bytes(head))
            if masked:
                self.writer.write(masked)
            await self.writer.drain()

    async def send_json(self, obj: dict) -> None:
        data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        await self._send_frame(0x1, data)

    async def send_bytes(self, data: bytes) -> None:
        await self._send_frame(0x2, data)

    async def _recv_frame(self, read_timeout: float = 90.0, *, keepalive: bool = False) -> tuple[int, bytes] | None:
        chunks: list[bytes] = []
        data_opcode: int | None = None
        awaiting_pong = False
        while True:
            hdr_timeout = (
                (self.pong_timeout_seconds if awaiting_pong else self.idle_ping_seconds)
                if keepalive else read_timeout
            )
            try:
                hdr = await asyncio.wait_for(self.reader.readexactly(2), timeout=hdr_timeout)
            except asyncio.TimeoutError:
                if not keepalive or awaiting_pong or self.closed:
                    raise
                try:
                    await self._send_frame(0x9, b"hb")
                except Exception:
                    return None
                awaiting_pong = True
                continue
            except (asyncio.IncompleteReadError, ConnectionError, EOFError):
                return None
            body_timeout = self.pong_timeout_seconds if keepalive else read_timeout
            b0, b1 = hdr[0], hdr[1]
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", await asyncio.wait_for(self.reader.readexactly(2), timeout=body_timeout))[0]
            elif length == 127:
                length = struct.unpack("!Q", await asyncio.wait_for(self.reader.readexactly(8), timeout=body_timeout))[0]
            if length > _MAX_WS_FRAME:
                raise WeChatError(502, "frame_too_large", True)
            mask = await asyncio.wait_for(self.reader.readexactly(4), timeout=body_timeout) if masked else b""
            payload = await asyncio.wait_for(self.reader.readexactly(length), timeout=body_timeout) if length else b""
            awaiting_pong = False
            if masked and payload:
                payload = _ws_mask(payload, mask)

            if opcode == 0x8:  # Close
                if not self._close_sent:
                    self._close_sent = True
                    try:
                        await self._send_frame(0x8, payload[:2])
                    except Exception:
                        pass
                return None
            if opcode == 0x9:  # Ping -> immediate Pong
                try:
                    await self._send_frame(0xA, payload)
                except Exception:
                    return None
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2):
                data_opcode = opcode
                chunks = [payload]
            elif opcode == 0x0:
                chunks.append(payload)
            else:
                continue
            if fin:
                body = b"".join(chunks)
                chunks.clear()
                if data_opcode in (0x1, 0x2):
                    return data_opcode, body
                data_opcode = None

    async def _recv_text(self, read_timeout: float = 90.0) -> str | None:
        while True:
            frame = await self._recv_frame(read_timeout=read_timeout)
            if frame is None:
                return None
            opcode, body = frame
            if opcode == 0x1:
                return body.decode("utf-8")

    async def handshake(self, timeout: float = 10.0) -> dict:
        await self.send_json({"type": "call.hello", "supportedProtocolVersions": list(CALL_PROTOCOL_VERSIONS)})
        raw = await self._recv_text(read_timeout=timeout)
        if raw is None:
            raise WeChatError(503, "closed", True)
        msg = json.loads(raw)
        if msg.get("type") in ("protocol.error", "call.error"):
            code = msg.get("code") or "call_error"
            status = 403 if code == "forbidden" else 400
            raise WeChatError(status, code, False)
        if msg.get("type") != "hello":
            raise WeChatError(502, "unexpected_hello", True)
        ver = msg.get("protocolVersion")
        if ver not in CALL_PROTOCOL_VERSIONS:
            raise WeChatError(400, "unsupported_protocol_version", False)
        self.protocol_version = int(ver)
        self._reader_task = asyncio.create_task(self._read_loop())
        return msg

    async def attach_media(self, client_id: str, owner_token: str, timeout: float = 10.0) -> dict:
        """Media socket handshake: media.attach -> media.ready (the send and receive tracks)."""
        await self.send_json({
            "type": "media.attach",
            "supportedProtocolVersions": list(CALL_PROTOCOL_VERSIONS),
            "clientId": client_id,
            "ownerToken": owner_token,
        })
        while True:
            raw = await self._recv_text(read_timeout=timeout)
            if raw is None:
                raise WeChatError(503, "closed", True)
            msg = json.loads(raw)
            mtype = msg.get("type")
            if mtype in ("protocol.error", "call.error"):
                code = msg.get("code") or "call_error"
                raise WeChatError(403 if code in ("forbidden", "not_owner") else 400, code, False)
            if mtype == "media.ready":
                break
        ver = msg.get("protocolVersion")
        if ver not in CALL_PROTOCOL_VERSIONS:
            raise WeChatError(400, "unsupported_protocol_version", False)
        self.protocol_version = int(ver)
        self._reader_task = asyncio.create_task(self._read_loop())
        return msg

    async def _read_loop(self) -> None:
        try:
            while True:
                frame = await self._recv_frame(keepalive=True)
                if frame is None:
                    break
                opcode, body = frame
                if opcode == 0x2:
                    wxcm = decode_wxcm_frame(body)
                    if wxcm is None:
                        log.debug("Ignoring malformed binary media frame (%d bytes)", len(body))
                        continue
                    if wxcm["kind"] == WXCM_KIND_PCM_S16LE:
                        await self._queue.put({
                            "type": "audio.chunk",
                            "trackId": wxcm["trackId"],
                            "generation": wxcm["generation"],
                            "sequence": wxcm["sequence"],
                            "timestampMicros": wxcm["timestampMicros"],
                            "pcm": wxcm["payload"],
                        }, is_media=True)
                    else:
                        await self._queue.put({
                            "type": "video.frame",
                            "kind": wxcm["kind"],
                            "flags": wxcm["flags"],
                            "trackId": wxcm["trackId"],
                            "generation": wxcm["generation"],
                            "sequence": wxcm["sequence"],
                            "timestampMicros": wxcm["timestampMicros"],
                            "payload": wxcm["payload"],
                        }, is_media=True)
                    continue
                try:
                    ev = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    log.warning("Ignoring malformed call WebSocket text frame (%d bytes): %s", len(body), exc)
                    continue
                if not isinstance(ev, dict):
                    log.warning("Ignoring non-object call WebSocket JSON frame: %s", type(ev).__name__)
                    continue
                if ev.get("type") == "command.result":
                    req_id = ev.get("requestId")
                    if (fut := self._pending_cmds.get(req_id)) and not fut.done():
                        fut.set_result(ev)
                    continue
                await self._queue.put(ev)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await self._queue.put(e)
        finally:
            self._closed = True
            for fut in list(self._pending_cmds.values()):
                if not fut.done():
                    fut.set_exception(WeChatError(503, "closed", True))
            await self._queue.put(None)

    async def events(self) -> AsyncIterator[dict]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def command(self, payload: dict, timeout: float = 10.0) -> dict:
        if self.closed:
            raise WeChatError(503, "closed", True)
        req_id = str(payload.get("requestId") or f"bridge-{uuid.uuid4().hex[:12]}")
        fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending_cmds[req_id] = fut
        try:
            await self.send_json({**payload, "requestId": req_id})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_cmds.pop(req_id, None)

    async def close(self) -> None:
        if self._writer_closed:
            return
        self._closing = True
        try:
            if not self._closed and not self._close_sent:
                self._close_sent = True
                await self._send_frame(0x8, b"\x03\xe8")
        except Exception:
            pass
        self._closed = True
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        self._writer_closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


# Attach calls_socket to WeChatClient
async def _open_calls_socket(self: WeChatClient, timeout: float = 10.0) -> tuple[CallsSocket, dict]:
    sock = await CallsSocket.connect(self.base + self._a("calls/socket"), self._token, timeout=timeout)
    try:
        hello = await sock.handshake(timeout=timeout)
        return sock, hello
    except Exception:
        await sock.close()
        raise


async def _open_call_media(self: WeChatClient, call_id: str, client_id: str, owner_token: str,
                           timeout: float = 10.0) -> tuple[CallsSocket, dict]:
    sock = await CallsSocket.connect(self.base + self._a(f"calls/{_id(call_id)}/media"), self._token, timeout=timeout)
    try:
        ready = await sock.attach_media(client_id, owner_token, timeout=timeout)
        return sock, ready
    except Exception:
        await sock.close()
        raise


WeChatClient.calls_socket = _open_calls_socket  # type: ignore[attr-defined]
WeChatClient.call_media = _open_call_media  # type: ignore[attr-defined]
