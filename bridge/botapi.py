"""Telegram HTTP Bot API client implementing the subset of Telethon's bot interface used by Bridge.

Used automatically in `topics` mode when `TG_API_ID` and `TG_API_HASH` are omitted, so the bridge can
run with `TG_BOT_TOKEN` alone (no https://my.telegram.org registration needed).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import mimetypes
import os
import shutil
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import httpcore
import httpx
from httpx._transports.default import map_httpcore_exceptions
from telethon import errors, events, functions, types, utils

log = logging.getLogger("bridge.botapi")

OFFICIAL_BOT_API_URL = "https://api.telegram.org"
OFFICIAL_UPLOAD_LIMIT = 50 * 1024 * 1024    # 50 MiB max upload on api.telegram.org
OFFICIAL_PHOTO_LIMIT = 10 * 1024 * 1024     # 10 MiB max sendPhoto on api.telegram.org
OFFICIAL_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # 20 MiB max getFile on api.telegram.org

_UNSET = object()
_MSG_THREAD_CACHE_MAX = 4096
_KNOWN_TOPICS_MAX = 4096
_RETRYABLE_HTTP_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
    httpcore.TimeoutException,
    httpcore.NetworkError,
    httpcore.ProxyError,
    httpcore.RemoteProtocolError,
)
_ALWAYS_RETRYABLE_HTTP_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
    httpcore.ConnectError,
    httpcore.ConnectTimeout,
    httpcore.PoolTimeout,
    httpcore.ProxyError,
    httpcore.RemoteProtocolError,
)
_IDEMPOTENT_BOT_METHODS = frozenset({
    "getMe",
    "getChat",
    "getChatMember",
    "getFile",
    "getUpdates",
    "deleteWebhook",
    "deleteMessage",
    "deleteMessages",
    "editForumTopic",
    "setChatTitle",
    "setChatPhoto",
    "setMyCommands",
    "setMyDefaultAdministratorRights",
    "answerCallbackQuery",
    "sendChatAction",
})


def _is_idempotent_bot_method(method: str) -> bool:
    return method in _IDEMPOTENT_BOT_METHODS or method.startswith("editMessage")


def _write_offset_atomic(path: Path, next_offset: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(str(next_offset))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise

_SERVICE_MESSAGE_KEYS = frozenset({
    "new_chat_members",
    "left_chat_member",
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "group_chat_created",
    "supergroup_chat_created",
    "channel_chat_created",
    "message_auto_delete_timer_changed",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "pinned_message",
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "chat_shared",
})

_PHOTO_EXTS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp"})
_PHOTO_MIMES = frozenset({"image/jpeg", "image/jpg", "image/png", "image/bmp", "image/webp"})

_GROUP_ADMIN_RIGHTS: dict[str, bool] = {
    "is_anonymous": False,
    "can_manage_chat": True,
    "can_delete_messages": True,
    "can_manage_video_chats": False,
    "can_restrict_members": False,
    "can_promote_members": False,
    "can_change_info": True,
    "can_invite_users": True,
}


@dataclass
class RequestChatButton:
    """Reply-keyboard button opening Telegram's native 'Select or Create Group' picker (`request_chat`)."""

    text: str
    request_id: int
    resize: bool = True
    single_use: bool = True


class BotApiFileTooBigError(errors.BadRequestError):
    """Raised when Telegram Bot API rejects a download/upload due to its file size cap."""

    def __init__(self, message: str = "file is too big"):
        super().__init__(request=None, message=message)


@dataclass
class AlbumMediaItem:
    """One photo or video item inside a Telegram `sendMediaGroup` album."""

    file: Any
    kind: str = "photo"  # "photo" | "video"
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    supports_streaming: bool = True
    thumb: Any = None
    cover: Any = None


class _UploadedBlob:
    def __init__(self, data: bytes, name: str):
        self.data = data
        self.name = name


class _BotMediaMarker:
    """Placeholder non-WebPage/Dice/Empty media object for incoming Bot API attachments."""

    def __init__(self, kind: str, file_unique_id: str | None = None):
        self.kind = kind
        self.document = SimpleNamespace(id=file_unique_id) if file_unique_id else None
        self.photo = None


def _build_socks_http_client(proxy_url: str, timeout: httpx.Timeout) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient over SOCKS4/SOCKS5: prefers socksio, falls back to python-socks."""
    try:
        return httpx.AsyncClient(proxy=proxy_url, trust_env=False, timeout=timeout)
    except ImportError:
        pass

    import anyio
    import httpcore
    from anyio._backends._asyncio import SocketStream
    from httpcore._backends.anyio import AnyIOStream
    from httpcore._backends.base import AsyncNetworkBackend, AsyncNetworkStream
    from python_socks.async_.asyncio import Proxy

    class _PythonSocksBackend(AsyncNetworkBackend):
        def __init__(self, url: str):
            self._url = url

        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Iterable[ Any ] | None = None,
        ) -> AsyncNetworkStream:
            try:
                proxy = Proxy.from_url(self._url)
                sock = await proxy.connect(dest_host=host, dest_port=port, timeout=timeout)
                if socket_options:
                    for opt in socket_options:
                        sock.setsockopt(*opt)
                return AnyIOStream(SocketStream(sock))
            except TimeoutError as exc:
                raise httpcore.ConnectTimeout(str(exc)) from exc
            except Exception as exc:
                raise httpcore.ConnectError(str(exc)) from exc

        async def sleep(self, seconds: float) -> None:
            await anyio.sleep(seconds)

    class _PoolTransport(httpx.AsyncBaseTransport):
        def __init__(self, pool: httpcore.AsyncConnectionPool):
            self._pool = pool

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            req = httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
            with map_httpcore_exceptions():
                resp = await self._pool.handle_async_request(req)
            if not (isinstance(resp.stream, Iterable) or hasattr(resp.stream, "__aiter__")):
                raise RuntimeError(f"Expected iterable response stream, got {type(resp.stream).__name__}")

            class _RespStream(httpx.AsyncByteStream):
                def __init__(self, s: Any):
                    self._s = s

                async def __aiter__(self):
                    with map_httpcore_exceptions():
                        async for part in self._s:
                            yield part

                async def aclose(self) -> None:
                    if hasattr(self._s, "aclose"):
                        await self._s.aclose()

            return httpx.Response(
                status_code=resp.status,
                headers=resp.headers,
                stream=_RespStream(resp.stream),
                extensions=resp.extensions,
            )

        async def aclose(self) -> None:
            await self._pool.aclose()

    pool = httpcore.AsyncConnectionPool(network_backend=_PythonSocksBackend(proxy_url))
    return httpx.AsyncClient(transport=_PoolTransport(pool), trust_env=False, timeout=timeout)


def _make_http_client(proxy: str, timeout: httpx.Timeout) -> httpx.AsyncClient:
    proxy = (proxy or "").strip()
    if not proxy:
        return httpx.AsyncClient(trust_env=False, timeout=timeout)
    if proxy.lower().startswith(("socks5://", "socks5h://", "socks4://", "socks4a://")):
        return _build_socks_http_client(proxy, timeout)
    return httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=timeout)


def _decode_cb_data(data: Any) -> str:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="replace")
    return str(data or "")


def _serialize_reply_button(btn: Any) -> dict[str, Any]:
    """Serialize a Telethon reply-keyboard button into a Bot API `KeyboardButton` dict."""
    inner = getattr(btn, "button", None)
    obj = inner if (inner is not None and not callable(inner)) else btn
    raw_text = getattr(obj, "text", None)
    entry: dict[str, Any] = {"text": raw_text if isinstance(raw_text, str) else ""}
    btype = getattr(obj, "type", None)
    cls_names = {type(obj).__name__, type(btype).__name__}
    if cls_names & {"ButtonTypeSimpleWebView", "KeyboardButtonSimpleWebView"}:
        raw_url = getattr(btype, "url", None) if btype is not None else None
        if not isinstance(raw_url, str):
            raw_url = getattr(obj, "url", None)
        if isinstance(raw_url, str) and raw_url:
            entry["web_app"] = {"url": raw_url}
    elif cls_names & {"KeyboardButtonRequestPhone", "ButtonTypeRequestPhone"}:
        entry["request_contact"] = True
    elif cls_names & {"KeyboardButtonRequestGeoLocation", "ButtonTypeRequestGeoLocation"}:
        entry["request_location"] = True
    return entry


def serialize_buttons(buttons: Any) -> dict[str, Any] | None:
    """Convert Telethon `Button.*` layouts or `ReplyKeyboardMarkup` into a Telegram Bot API `reply_markup` dict."""
    if buttons is None:
        return None
    if isinstance(buttons, types.ReplyKeyboardHide):
        return {"remove_keyboard": True}
    if isinstance(buttons, types.ReplyKeyboardForceReply):
        out_fr: dict[str, Any] = {"force_reply": True}
        if getattr(buttons, "selective", False):
            out_fr["selective"] = True
        if ph := getattr(buttons, "placeholder", None):
            out_fr["input_field_placeholder"] = str(ph)
        return out_fr
    if isinstance(buttons, types.ReplyKeyboardMarkup):
        kb_rows: list[list[dict[str, Any]]] = []
        for row in getattr(buttons, "rows", None) or ():
            cur_row = [_serialize_reply_button(b) for b in (getattr(row, "buttons", None) or ())]
            if cur_row:
                kb_rows.append(cur_row)
        out_kb: dict[str, Any] = {"keyboard": kb_rows}
        if getattr(buttons, "resize", False):
            out_kb["resize_keyboard"] = True
        if getattr(buttons, "single_use", False):
            out_kb["one_time_keyboard"] = True
        if getattr(buttons, "selective", False):
            out_kb["selective"] = True
        if getattr(buttons, "persistent", False):
            out_kb["is_persistent"] = True
        if ph := getattr(buttons, "placeholder", None):
            out_kb["input_field_placeholder"] = str(ph)
        return out_kb
    if not isinstance(buttons, (list, tuple)):
        buttons = [[buttons]]
    elif buttons and not isinstance(buttons[0], (list, tuple)):
        buttons = [list(buttons)]

    inline_rows: list[list[dict[str, Any]]] = []
    reply_rows: list[list[dict[str, Any]]] = []
    resize = False
    single_use = False
    persistent = False

    for row in buttons:
        cur_inline: list[dict[str, Any]] = []
        cur_reply: list[dict[str, Any]] = []
        for btn in row:
            if isinstance(btn, RequestChatButton):
                if btn.resize:
                    resize = True
                if btn.single_use:
                    single_use = True
                cur_reply.append({
                    "text": btn.text,
                    "request_chat": {
                        "request_id": int(btn.request_id),
                        "chat_is_channel": False,
                        "user_administrator_rights": dict(_GROUP_ADMIN_RIGHTS),
                        "bot_administrator_rights": dict(_GROUP_ADMIN_RIGHTS),
                    },
                })
                continue
            inner = getattr(btn, "button", None)
            if inner is not None and not callable(inner):
                if getattr(btn, "resize", False):
                    resize = True
                if getattr(btn, "single_use", False):
                    single_use = True
                if getattr(btn, "persistent", False):
                    persistent = True
                cur_reply.append(_serialize_reply_button(btn))
                continue
            btype = getattr(btn, "type", None)
            if {type(btn).__name__, type(btype).__name__} & {
                "ButtonTypeSimpleWebView", "KeyboardButtonSimpleWebView",
            }:
                cur_reply.append(_serialize_reply_button(btn))
                continue
            raw_text = getattr(btn, "text", None)
            text = raw_text if isinstance(raw_text, str) else ""
            raw_url = getattr(btype, "url", None) if btype is not None else None
            if not isinstance(raw_url, str):
                raw_url = getattr(btn, "url", None)
            url = raw_url if isinstance(raw_url, str) and raw_url else None
            has_cb = (btype is not None and hasattr(btype, "data")) or (
                hasattr(btn, "data") and not callable(getattr(btn, "data", None))
            )
            if url:
                cur_inline.append({"text": text, "url": url})
            elif has_cb:
                raw_data = getattr(btype, "data", None) if (btype is not None and hasattr(btype, "data")) else btn.data
                cur_inline.append({"text": text, "callback_data": _decode_cb_data(raw_data)})
            elif btype is not None and hasattr(btype, "query"):
                key = "switch_inline_query_current_chat" if getattr(btype, "same_peer", False) else "switch_inline_query"
                cur_inline.append({"text": text, key: str(getattr(btype, "query", "") or "")})
            elif text:
                cur_reply.append({"text": text})
        if cur_inline:
            inline_rows.append(cur_inline)
        if cur_reply:
            reply_rows.append(cur_reply)

    if inline_rows:
        return {"inline_keyboard": inline_rows}
    if reply_rows:
        out: dict[str, Any] = {"keyboard": reply_rows}
        if resize:
            out["resize_keyboard"] = True
        if single_use:
            out["one_time_keyboard"] = True
        if persistent:
            out["is_persistent"] = True
        return out
    return {"inline_keyboard": []}


def _normalize_parse_mode(parse_mode: Any) -> str | None:
    if not parse_mode:
        return None
    if isinstance(parse_mode, str):
        low = parse_mode.strip().lower()
        if low == "html":
            return "HTML"
        if low in ("markdown", "md"):
            return "Markdown"
        if low == "markdownv2":
            return "MarkdownV2"
        return parse_mode
    # Custom parser objects such as `bridge.tghtml.HTML`: Bot API natively supports `<tg-time>` in HTML mode.
    return "HTML"


def _map_bot_api_error(code: int, desc: str, parameters: dict[str, Any] | None = None) -> errors.RPCError:
    params = parameters or {}
    low = (desc or "").lower()
    if code == 429:
        retry_after = int(params.get("retry_after") or 1)
        return errors.FloodWaitError(request=None, capture=retry_after)
    if "message is not modified" in low:
        return errors.MessageNotModifiedError(request=None)
    if "chat title is not modified" in low:
        return errors.ChatNotModifiedError(request=None)
    if "topic_not_modified" in low:
        return errors.BadRequestError(request=None, message="TOPIC_NOT_MODIFIED")
    if "message thread not found" in low or "topic_deleted" in low or "topic_id_invalid" in low:
        return errors.TopicDeletedError(request=None)
    if "file is too big" in low or code == 413:
        return BotApiFileTooBigError(desc or "file is too big")
    if "caption is too long" in low:
        return errors.MediaCaptionTooLongError(request=None)
    if "chat not found" in low or "group chat was upgraded" in low or "peer_id_invalid" in low:
        return errors.ChatIdInvalidError(request=None)
    if code == 403 or any(p in low for p in (
        "bot was kicked",
        "bot was blocked",
        "bot is not a member",
        "user is deactivated",
        "have no rights to send",
        "chat_write_forbidden",
    )):
        return errors.ChatWriteForbiddenError(request=None)
    if any(p in low for p in ("not enough rights", "need administrator rights", "chat_admin_required")):
        return errors.ChatAdminRequiredError(request=None)
    if code == 400:
        return errors.BadRequestError(request=None, message=desc or "Bad Request")
    return errors.RPCError(request=None, message=desc or f"HTTP {code}", code=code)


def _encode_multipart_fields(fields: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in fields.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (dict, list)):
            out[k] = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        else:
            out[k] = str(v)
    return out


def _inspect_upload_source(file: Any, mime_hint: str | None = None) -> tuple[str, str, int]:
    """Return `(filename, mime_type, size_bytes)` without consuming `file`."""
    if isinstance(file, _UploadedBlob):
        name = file.name
        size = len(file.data)
    elif isinstance(file, (str, os.PathLike)):
        p = os.fspath(file)
        name = os.path.basename(p) or "file.bin"
        size = os.path.getsize(p) if os.path.isfile(p) else 0
    elif isinstance(file, (bytes, bytearray)):
        name = "file.bin"
        size = len(file)
    elif hasattr(file, "read"):
        raw_name = getattr(file, "name", None)
        name = os.path.basename(str(raw_name)) if raw_name else "file.bin"
        size = 0
        if hasattr(file, "getvalue"):
            size = len(file.getvalue())
        elif hasattr(file, "seek") and hasattr(file, "tell"):
            try:
                pos = file.tell()
                file.seek(0, os.SEEK_END)
                size = file.tell() - pos
                file.seek(pos)
            except OSError:
                size = 0
    else:
        name = "file.bin"
        size = 0

    mime = (mime_hint or "").strip().lower()
    if not mime or mime == "application/octet-stream":
        guessed, _ = mimetypes.guess_type(name)
        mime = (guessed or mime or "application/octet-stream").lower()
    return name, mime, size


def _open_upload_tuple(file: Any, name: str, mime: str) -> tuple[tuple[str, Any, str], Any]:
    """Return `((filename, content_or_fp, mime), closable_fp_or_None)`."""
    if isinstance(file, _UploadedBlob):
        return (name, file.data, mime), None
    if isinstance(file, (str, os.PathLike)):
        fp = open(os.fspath(file), "rb")  # noqa: SIM115
        return (name, fp, mime), fp
    if isinstance(file, (bytes, bytearray)):
        return (name, bytes(file), mime), None
    if hasattr(file, "getvalue"):
        pos = file.tell() if hasattr(file, "tell") else 0
        buf = file.getvalue()
        return (name, buf[pos:] if pos else buf, mime), None
    if hasattr(file, "read"):
        if hasattr(file, "seek"):
            try:
                file.seek(0)
            except OSError:
                pass
        return (name, file.read(), mime), None
    raise TypeError(f"Unsupported upload object: {type(file)!r}")


def _bot_raw_media_uid(raw: dict[str, Any]) -> str:
    """Stable Telegram `file_unique_id` for media in a Bot API Message dict, or empty string."""
    if isinstance(photos := raw.get("photo"), list) and photos:
        uid = photos[-1].get("file_unique_id")
        return f"uid:{uid}" if uid else ""
    for key in ("sticker", "voice", "video_note", "animation", "video", "audio", "document"):
        if isinstance(obj := raw.get(key), dict):
            uid = obj.get("file_unique_id")
            return f"uid:{uid}" if uid else ""
    loc = raw.get("location")
    if not isinstance(loc, dict) and isinstance(venue := raw.get("venue"), dict):
        loc = venue.get("location")
    if isinstance(loc, dict):
        lat, lng = loc.get("latitude"), loc.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
            return f"geo:{lat:.5f},{lng:.5f}"
    return ""


def _parse_bot_forward(raw: dict[str, Any]) -> SimpleNamespace | None:
    """Extract Telegram native forward metadata from Bot API `forward_origin` (7.0+) or legacy `forward_*` fields."""
    origin = raw.get("forward_origin")
    if isinstance(origin, dict) and origin.get("date") is not None:
        otype = str(origin.get("type") or "")
        date_val = int(origin["date"])
        if otype == "user":
            su = origin.get("sender_user") if isinstance(origin.get("sender_user"), dict) else {}
            uid = int(su["id"]) if su.get("id") is not None else None
            return SimpleNamespace(
                date=date_val, origin_type="user", from_user_id=uid, from_chat_id=None,
                channel_post=None, from_name=None,
            )
        if otype == "hidden_user":
            return SimpleNamespace(
                date=date_val, origin_type="hidden_user", from_user_id=None, from_chat_id=None,
                channel_post=None, from_name=str(origin.get("sender_user_name") or "") or None,
            )
        if otype == "chat":
            sc = origin.get("sender_chat") if isinstance(origin.get("sender_chat"), dict) else {}
            cid = int(sc["id"]) if sc.get("id") is not None else None
            return SimpleNamespace(
                date=date_val, origin_type="chat", from_user_id=None, from_chat_id=cid,
                channel_post=None, from_name=None,
            )
        if otype == "channel":
            ch = origin.get("chat") if isinstance(origin.get("chat"), dict) else {}
            cid = int(ch["id"]) if ch.get("id") is not None else None
            mid = int(origin["message_id"]) if origin.get("message_id") is not None else None
            return SimpleNamespace(
                date=date_val, origin_type="channel", from_user_id=None, from_chat_id=cid,
                channel_post=mid, from_name=None,
            )
        return SimpleNamespace(
            date=date_val, origin_type=otype or "unknown", from_user_id=None, from_chat_id=None,
            channel_post=None, from_name=None,
        )
    if raw.get("forward_date") is not None:
        date_val = int(raw["forward_date"])
        ff = raw.get("forward_from") if isinstance(raw.get("forward_from"), dict) else {}
        fc = raw.get("forward_from_chat") if isinstance(raw.get("forward_from_chat"), dict) else {}
        uid = int(ff["id"]) if ff.get("id") is not None else None
        cid = int(fc["id"]) if fc.get("id") is not None else None
        mid = int(raw["forward_from_message_id"]) if raw.get("forward_from_message_id") is not None else None
        fname = str(raw.get("forward_sender_name") or "") or None
        otype = "user" if uid is not None else ("channel" if mid is not None else ("chat" if cid is not None else "hidden_user"))
        return SimpleNamespace(
            date=date_val, origin_type=otype, from_user_id=uid, from_chat_id=cid,
            channel_post=mid, from_name=fname,
        )
    return None


def _bot_entities_to_tl(raw_entities: Any) -> list:
    """Convert Telegram Bot API MessageEntity dicts into Telethon `types.MessageEntity*` objects."""
    if not isinstance(raw_entities, list):
        return []
    out: list = []
    for e in raw_entities:
        if not isinstance(e, dict):
            continue
        etype = str(e.get("type") or "")
        try:
            off = int(e["offset"])
            ln = int(e["length"])
        except (KeyError, TypeError, ValueError):
            continue
        if ln <= 0:
            continue
        if etype == "bold":
            out.append(types.MessageEntityBold(offset=off, length=ln))
        elif etype == "italic":
            out.append(types.MessageEntityItalic(offset=off, length=ln))
        elif etype == "underline":
            out.append(types.MessageEntityUnderline(offset=off, length=ln))
        elif etype == "strikethrough":
            out.append(types.MessageEntityStrike(offset=off, length=ln))
        elif etype == "spoiler":
            out.append(types.MessageEntitySpoiler(offset=off, length=ln))
        elif etype == "code":
            out.append(types.MessageEntityCode(offset=off, length=ln))
        elif etype == "pre":
            out.append(types.MessageEntityPre(offset=off, length=ln, language=str(e.get("language") or "")))
        elif etype == "text_link":
            out.append(types.MessageEntityTextUrl(offset=off, length=ln, url=str(e.get("url") or "")))
        elif etype == "url":
            out.append(types.MessageEntityUrl(offset=off, length=ln))
        elif etype == "email":
            out.append(types.MessageEntityEmail(offset=off, length=ln))
        elif etype == "blockquote":
            out.append(types.MessageEntityBlockquote(offset=off, length=ln))
        elif etype == "expandable_blockquote":
            out.append(types.MessageEntityBlockquote(offset=off, length=ln, collapsed=True))
        elif etype == "custom_emoji":
            try:
                out.append(types.MessageEntityCustomEmoji(offset=off, length=ln, document_id=int(e["custom_emoji_id"])))
            except (KeyError, TypeError, ValueError):
                pass
        elif etype == "text_mention":
            user = e.get("user") if isinstance(e.get("user"), dict) else {}
            if user.get("id") is not None:
                try:
                    out.append(types.MessageEntityMentionName(offset=off, length=ln, user_id=int(user["id"])))
                except (TypeError, ValueError):
                    pass
    return out


class BotSentMessage:
    """Sent message wrapper matching the attributes Bridge reads from Telethon's Message."""

    def __init__(self, raw: dict[str, Any]):
        self.id = int(raw["message_id"])
        self.chat_id = int((raw.get("chat") or {}).get("id") or 0)
        self.date = int(raw["date"]) if raw.get("date") is not None else None
        self.message = raw.get("text") or raw.get("caption") or ""
        self._media_uid = _bot_raw_media_uid(raw)
        has_media = any(
            k in raw for k in ("photo", "document", "video", "voice", "audio", "sticker", "animation", "location", "venue")
        )
        self.media = types.MessageMediaDocument() if has_media else None


class BotIncomingMessage:
    """Incoming Bot API Message wrapper matching Telethon's `event.message` interface."""

    def __init__(self, client: BotApiClient, raw: dict[str, Any]):
        self._client = client
        self._raw = raw
        self.id = int(raw["message_id"])
        self.date = int(raw["date"]) if raw.get("date") is not None else None
        gid = raw.get("media_group_id")
        self.grouped_id: str | None = str(gid) if gid is not None and str(gid) else None
        self.message = raw.get("text") or raw.get("caption") or ""
        raw_entities = raw.get("entities") if raw.get("text") is not None else raw.get("caption_entities")
        self.entities = _bot_entities_to_tl(raw_entities)
        self.fwd_from = _parse_bot_forward(raw)
        self._media_uid = _bot_raw_media_uid(raw)
        self.via_bot_id = int(vb["id"]) if isinstance(vb := raw.get("via_bot"), dict) and vb.get("id") else None
        self.action = next((k for k in _SERVICE_MESSAGE_KEYS if k in raw), None)
        self.client = None  # tells core._tg_media not to attempt MTProto parallel download

        contact = raw.get("contact")
        self.contact = (
            SimpleNamespace(phone_number=str(contact.get("phone_number") or ""))
            if isinstance(contact, dict) else None
        )
        cs = raw.get("chat_shared")
        self.chat_shared = (
            SimpleNamespace(request_id=int(cs["request_id"]), chat_id=int(cs["chat_id"]))
            if isinstance(cs, dict) and cs.get("request_id") is not None and cs.get("chat_id") is not None
            else None
        )

        is_topic = bool(raw.get("is_topic_message")) and bool(raw.get("message_thread_id"))
        topic_id = int(raw["message_thread_id"]) if is_topic else None
        reply_msg = raw.get("reply_to_message") if isinstance(raw.get("reply_to_message"), dict) else None
        reply_id = int(reply_msg["message_id"]) if reply_msg and reply_msg.get("message_id") else None
        is_topic_root_reply = bool(
            reply_msg and ("forum_topic_created" in reply_msg or (topic_id is not None and reply_id == topic_id))
        )
        raw_quote = raw.get("quote") if isinstance(raw.get("quote"), dict) else None
        quote_text = (
            raw_quote.get("text")
            if raw_quote and isinstance(raw_quote.get("text"), str) and raw_quote.get("text")
            else None
        )
        raw_q_pos = raw_quote.get("position") if raw_quote else None
        quote_offset = (
            int(raw_q_pos)
            if isinstance(raw_q_pos, int) and not isinstance(raw_q_pos, bool) and raw_q_pos >= 0
            else None
        )
        self._reply_to_text: str | None = (
            str(reply_msg.get("text") or reply_msg.get("caption") or "")
            if reply_msg and not is_topic_root_reply
            else None
        )
        if is_topic and topic_id is not None:
            if reply_id and not is_topic_root_reply:
                self.reply_to = SimpleNamespace(
                    forum_topic=True,
                    reply_to_msg_id=reply_id,
                    reply_to_top_id=topic_id,
                    quote=bool(quote_text),
                    quote_text=quote_text,
                    quote_offset=quote_offset,
                )
            else:
                self.reply_to = SimpleNamespace(forum_topic=True, reply_to_msg_id=topic_id, reply_to_top_id=None)
        elif reply_id:
            self.reply_to = SimpleNamespace(
                forum_topic=False,
                reply_to_msg_id=reply_id,
                reply_to_top_id=None,
                quote=bool(quote_text),
                quote_text=quote_text,
                quote_offset=quote_offset,
            )
        else:
            self.reply_to = None

        self.photo = False
        self.sticker = False
        self.voice = False
        self.video = False
        self.video_note = False
        self.gif = False
        self.media: Any = None
        self.file: Any = None
        self._file_id: str | None = None
        self._init_media(raw)

    def _init_media(self, raw: dict[str, Any]) -> None:
        if isinstance(dice := raw.get("dice"), dict):
            self.media = types.MessageMediaDice(
                value=int(dice.get("value") or 0),
                emoticon=str(dice.get("emoji") or ""),
            )
            return

        # Check `venue` BEFORE `location`: Bot API populates both fields for venues.
        if isinstance(venue := raw.get("venue"), dict):
            vloc = venue.get("location") if isinstance(venue.get("location"), dict) else raw.get("location")
            if isinstance(vloc, dict):
                lat, lng = vloc.get("latitude"), vloc.get("longitude")
                if isinstance(lat, (int, float)) and not isinstance(lat, bool) and isinstance(lng, (int, float)) and not isinstance(lng, bool):
                    self.media = types.MessageMediaVenue(
                        geo=types.GeoPoint(long=float(lng), lat=float(lat), access_hash=0),
                        title=str(venue.get("title") or ""),
                        address=str(venue.get("address") or ""),
                        provider="",
                        venue_id=str(venue.get("foursquare_id") or venue.get("google_place_id") or ""),
                        venue_type=str(venue.get("foursquare_type") or venue.get("google_place_type") or ""),
                    )
                    return

        if isinstance(loc := raw.get("location"), dict):
            lat, lng = loc.get("latitude"), loc.get("longitude")
            if isinstance(lat, (int, float)) and not isinstance(lat, bool) and isinstance(lng, (int, float)) and not isinstance(lng, bool):
                self.media = types.MessageMediaGeo(
                    geo=types.GeoPoint(long=float(lng), lat=float(lat), access_hash=0),
                )
                return

        if isinstance(photos := raw.get("photo"), list) and photos:
            best = photos[-1]
            self.photo = True
            self._set_file(best.get("file_id"), best.get("file_unique_id"), best.get("file_size"),
                           "image/jpeg", ".jpg", "photo.jpg", "photo")
            return

        if isinstance(st := raw.get("sticker"), dict):
            self.sticker = True
            if st.get("is_animated"):
                mime, ext, name = "application/x-tgsticker", ".tgs", "sticker.tgs"
            elif st.get("is_video"):
                mime, ext, name = "video/webm", ".webm", "sticker.webm"
            else:
                mime, ext, name = "image/webp", ".webp", "sticker.webp"
            self._set_file(st.get("file_id"), st.get("file_unique_id"), st.get("file_size"),
                           mime, ext, name, "sticker")
            return

        if isinstance(vc := raw.get("voice"), dict):
            self.voice = True
            mime = str(vc.get("mime_type") or "audio/ogg")
            self._set_file(vc.get("file_id"), vc.get("file_unique_id"), vc.get("file_size"),
                           mime, ".ogg", "voice.ogg", "voice")
            return

        if isinstance(vn := raw.get("video_note"), dict):
            self.video_note = True
            self._set_file(vn.get("file_id"), vn.get("file_unique_id"), vn.get("file_size"),
                           "video/mp4", ".mp4", "video_note.mp4", "video_note")
            return

        # Check `animation` BEFORE `document`: Bot API populates both fields for GIFs/animations.
        if isinstance(an := raw.get("animation"), dict):
            self.gif = True
            mime = str(an.get("mime_type") or "video/mp4")
            default_ext = ".gif" if "gif" in mime.lower() else ".mp4"
            fname = str(an.get("file_name") or f"animation{default_ext}")
            ext = os.path.splitext(fname)[1].lower() or default_ext
            self._set_file(an.get("file_id"), an.get("file_unique_id"), an.get("file_size"),
                           mime, ext, fname, "animation")
            return

        if isinstance(vd := raw.get("video"), dict):
            self.video = True
            mime = str(vd.get("mime_type") or "video/mp4")
            fname = str(vd.get("file_name") or "video.mp4")
            ext = os.path.splitext(fname)[1].lower() or ".mp4"
            self._set_file(vd.get("file_id"), vd.get("file_unique_id"), vd.get("file_size"),
                           mime, ext, fname, "video")
            return

        if isinstance(au := raw.get("audio"), dict):
            mime = str(au.get("mime_type") or "audio/mpeg")
            ext = mimetypes.guess_extension(mime) or ".mp3"
            fname = str(au.get("file_name") or ((str(au.get("title") or "audio")) + ext))
            ext = os.path.splitext(fname)[1].lower() or ext
            self._set_file(au.get("file_id"), au.get("file_unique_id"), au.get("file_size"),
                           mime, ext, fname, "audio")
            return

        if isinstance(doc := raw.get("document"), dict):
            mime = str(doc.get("mime_type") or "application/octet-stream")
            fname = str(doc.get("file_name") or "")
            ext = os.path.splitext(fname)[1].lower() or (mimetypes.guess_extension(mime) or "")
            self._set_file(doc.get("file_id"), doc.get("file_unique_id"), doc.get("file_size"),
                           mime, ext, fname or None, "document")

    def _set_file(self, file_id: Any, unique_id: Any, size: Any, mime: str, ext: str,
                  name: str | None, kind: str) -> None:
        if not file_id:
            return
        self._file_id = str(file_id)
        self.media = _BotMediaMarker(kind, str(unique_id) if unique_id else None)
        self.file = SimpleNamespace(
            size=int(size) if size else 0,
            mime_type=mime,
            ext=ext,
            name=name,
        )

    async def download_media(self, file: Any = bytes) -> bytes | str | None:
        if not self._file_id:
            return None
        return await self._client.download_file_by_id(self._file_id, file=file)


class BotMessageEvent:
    """Incoming message event matching Telethon's `events.NewMessage.Event`."""

    def __init__(self, client: BotApiClient, raw: dict[str, Any]):
        self._client = client
        chat_raw = raw.get("chat") or {}
        self.chat_id = int(chat_raw.get("id") or 0)
        self.is_private = chat_raw.get("type") == "private"
        sender = raw.get("from") or {}
        self.sender_id = int(sender["id"]) if sender.get("id") is not None else None
        self.chat = SimpleNamespace(
            id=self.chat_id,
            title=chat_raw.get("title") or "",
            forum=bool(chat_raw.get("is_forum", False)),
            type=chat_raw.get("type") or "",
        )
        self.message = BotIncomingMessage(client, raw)
        self.raw_text = self.message.message
        self.contact = self.message.contact

    async def get_chat(self) -> SimpleNamespace:
        return self.chat

    async def reply(self, text: str, **kw) -> BotSentMessage:
        return await self._client.send_message(self.chat_id, text, reply_to=self.message.id, **kw)

    async def respond(self, text: str, **kw) -> BotSentMessage:
        topic = None
        r = self.message.reply_to
        if r is not None and getattr(r, "forum_topic", False):
            topic = getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)
        return await self._client.send_message(self.chat_id, text, reply_to=topic, **kw)

    async def delete(self) -> None:
        await self._client.delete_messages(self.chat_id, [self.message.id])


class BotCallbackEvent:
    """Incoming inline button press matching Telethon's `events.CallbackQuery.Event`."""

    def __init__(self, client: BotApiClient, raw: dict[str, Any]):
        self._client = client
        self.query_id = str(raw.get("id") or "")
        sender = raw.get("from") or {}
        self.sender_id = int(sender["id"]) if sender.get("id") is not None else None
        msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        self.chat_id = int(chat["id"]) if chat.get("id") is not None else self.sender_id
        self.msg_id = int(msg["message_id"]) if msg.get("message_id") is not None else None
        self.message_id = self.msg_id
        self._raw_message = msg
        self._has_media = any(k in msg for k in ("photo", "document", "video", "voice", "audio", "animation"))
        self.data = str(raw.get("data") or "").encode("utf-8")

    async def get_message(self) -> BotIncomingMessage | None:
        if not self._raw_message or self.msg_id is None:
            return None
        return BotIncomingMessage(self._client, self._raw_message)

    async def answer(self, message: str | None = None, *, alert: bool = False) -> None:
        if not self.query_id:
            return
        params: dict[str, Any] = {"callback_query_id": self.query_id}
        if message:
            params["text"] = message
        if alert:
            params["show_alert"] = True
        try:
            await self._client._api("answerCallbackQuery", json_body=params)
        except Exception as e:
            log.debug("answerCallbackQuery failed: %s", e)

    async def edit(self, text: str | None = None, **kw) -> BotSentMessage | None:
        if self.chat_id is None or self.msg_id is None:
            return None
        if "buttons" not in kw:
            kw["buttons"] = None
        if text is not None and self._has_media:
            return await self._client.edit_caption(self.chat_id, self.msg_id, text, **kw)
        return await self._client.edit_message(self.chat_id, self.msg_id, text, **kw)


class BotApiClient:
    """Lightweight async Telegram Bot API client (`TG_BOT_TOKEN` only, no `TG_API_ID`/`TG_API_HASH`)."""

    def __init__(
        self,
        bot_token: str,
        *,
        proxy: str = "",
        base_url: str = OFFICIAL_BOT_API_URL,
        state_dir: str | Path | None = None,
        flood_sleep_threshold: int = 60,
        resolve_reply: Callable[[int, int], tuple[int | None, int | None]] | None = None,
        poll_timeout: int = 30,
        http_client: httpx.AsyncClient | None = None,
    ):
        self._token = bot_token.strip()
        self._proxy = (proxy or "").strip()
        self._base_url = (base_url or OFFICIAL_BOT_API_URL).strip().rstrip("/")
        host = (urlparse(self._base_url).hostname or "").lower()
        self._is_official_api = host == "api.telegram.org"
        self.max_upload_bytes: int | None = OFFICIAL_UPLOAD_LIMIT if self._is_official_api else None
        self.max_download_bytes: int | None = OFFICIAL_DOWNLOAD_LIMIT if self._is_official_api else None
        self._photo_max_bytes: int | None = OFFICIAL_PHOTO_LIMIT if self._is_official_api else None
        self.flood_sleep_threshold = max(0, int(flood_sleep_threshold))
        self._resolve_reply = resolve_reply
        self._poll_timeout = max(0, int(poll_timeout))
        self._poll_error_delay = 2.0

        self._api_prefix = f"{self._base_url}/bot{self._token}/"
        self._file_prefix = f"{self._base_url}/file/bot{self._token}/"
        self._external_http = http_client is not None
        self._http: httpx.AsyncClient | None = http_client
        self._connected = False
        self._stop_event = asyncio.Event()
        self._poll_req_task: asyncio.Task | None = None
        self._me: SimpleNamespace | None = None

        self._offset_path = Path(state_dir) / "botapi.offset" if state_dir is not None else None
        self._offset: int | None = self._load_offset()
        self._persisted_offset: int | None = self._offset
        self._offset_lock = asyncio.Lock()

        self._handlers: list[tuple[Callable, Any]] = []
        self._handler_tasks: set[asyncio.Task] = set()
        self._known_topics: OrderedDict[tuple[int, int], None] = OrderedDict()
        self._msg_threads: OrderedDict[tuple[int, int], int] = OrderedDict()

    def _load_offset(self) -> int | None:
        if self._offset_path is None or not self._offset_path.is_file():
            return None
        try:
            return int(self._offset_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _save_offset(self, next_offset: int) -> None:
        self._offset = next_offset
        if self._offset_path is None:
            return
        try:
            _write_offset_atomic(self._offset_path, next_offset)
            self._persisted_offset = next_offset
        except OSError:
            pass

    async def _flush_offset(self) -> None:
        if self._offset_path is None or self._offset is None or self._offset == self._persisted_offset:
            return
        async with self._offset_lock:
            target = self._offset
            if target is None or target == self._persisted_offset:
                return
            try:
                await asyncio.to_thread(_write_offset_atomic, self._offset_path, target)
                self._persisted_offset = target
            except OSError:
                pass

    def _remember_topic(self, chat_id: int, topic_id: int) -> None:
        key = (int(chat_id), int(topic_id))
        self._known_topics[key] = None
        self._known_topics.move_to_end(key)
        while len(self._known_topics) > _KNOWN_TOPICS_MAX:
            self._known_topics.popitem(last=False)

    def _remember_msg_thread(self, chat_id: int, msg_id: int, topic_id: int) -> None:
        self._remember_topic(chat_id, topic_id)
        key = (int(chat_id), int(msg_id))
        self._msg_threads[key] = int(topic_id)
        self._msg_threads.move_to_end(key)
        while len(self._msg_threads) > _MSG_THREAD_CACHE_MAX:
            self._msg_threads.popitem(last=False)

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = _make_http_client(self._proxy, httpx.Timeout(60.0, connect=15.0))
        return self._http

    async def _api(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: httpx.Timeout | float | None = None,
    ) -> Any:
        http = self._ensure_http()
        url = self._api_prefix + method
        req_kw: dict[str, Any] = {}
        if timeout is not None:
            req_kw["timeout"] = timeout

        for attempt in range(3):
            try:
                if files is not None:
                    for _, ftuple in files.items():
                        fp = ftuple[1] if isinstance(ftuple, tuple) and len(ftuple) >= 2 else None
                        if hasattr(fp, "seek"):
                            try:
                                fp.seek(0)
                            except OSError:
                                pass
                    resp = await http.post(url, data=_encode_multipart_fields(data or {}), files=files, **req_kw)
                else:
                    clean_json = {k: v for k, v in (json_body or {}).items() if v is not None}
                    resp = await http.post(url, json=clean_json, **req_kw)
            except _RETRYABLE_HTTP_ERRORS as exc:
                exc._tg_origin = True
                can_retry = isinstance(exc, _ALWAYS_RETRYABLE_HTTP_ERRORS) or _is_idempotent_bot_method(method)
                if attempt < 2 and can_retry:
                    delay = 0.5 * (attempt + 1)
                    log.warning(
                        "Telegram Bot API %s transient %s (%s); retrying in %.1fs (%d/2)",
                        method, type(exc).__name__, exc, delay, attempt + 1,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

            try:
                payload = resp.json()
            except ValueError:
                if resp.status_code == 413:
                    raise BotApiFileTooBigError("Request Entity Too Large") from None
                raise errors.RPCError(
                    request=None, message=f"Invalid Bot API response ({resp.status_code})", code=resp.status_code
                ) from None

            if isinstance(payload, dict) and payload.get("ok") is True:
                return payload.get("result")

            code = int(payload.get("error_code") or resp.status_code or 400) if isinstance(payload, dict) else resp.status_code
            desc = str(payload.get("description") or "") if isinstance(payload, dict) else ""
            params = payload.get("parameters") if isinstance(payload, dict) else None
            err = _map_bot_api_error(code, desc, params if isinstance(params, dict) else None)
            if isinstance(err, errors.FloodWaitError) and attempt < 2 and err.seconds <= self.flood_sleep_threshold:
                log.warning("Telegram Bot API rate-limited %s; sleeping %ds", method, err.seconds)
                await asyncio.sleep(max(1, err.seconds))
                continue
            raise err
        raise AssertionError("unreachable")

    # ======================================================================
    # Lifecycle & Telethon-compatible helpers
    # ======================================================================
    async def start(self, *, bot_token: str | None = None) -> BotApiClient:
        if bot_token:
            self._token = bot_token.strip()
            self._api_prefix = f"{self._base_url}/bot{self._token}/"
            self._file_prefix = f"{self._base_url}/file/bot{self._token}/"
        self._stop_event.clear()
        self._ensure_http()
        await self.get_me()
        try:
            await self._api("deleteWebhook", json_body={"drop_pending_updates": False})
        except _RETRYABLE_HTTP_ERRORS as e:
            log.warning("Could not clear webhook on startup (%s); continuing with getUpdates", e)
        try:
            await self._api("setMyDefaultAdministratorRights", json_body={
                "rights": {**_GROUP_ADMIN_RIGHTS, "can_pin_messages": True, "can_manage_topics": True},
                "for_channels": False,
            })
        except Exception as e:
            log.debug("Could not set default admin rights: %s", e)
        self._connected = True
        return self

    def is_connected(self) -> bool:
        return self._connected

    async def disconnect(self) -> None:
        self._connected = False
        self._stop_event.set()
        if self._poll_req_task is not None and not self._poll_req_task.done():
            self._poll_req_task.cancel()
        current = asyncio.current_task()
        pending = [t for t in list(self._handler_tasks) if not t.done() and t is not current]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._handler_tasks.clear()
        await self._flush_offset()
        if self._http is not None and not self._external_http:
            http, self._http = self._http, None
            await http.aclose()

    async def get_me(self) -> SimpleNamespace:
        res = await self._api("getMe")
        self._me = SimpleNamespace(
            id=int(res["id"]),
            username=str(res.get("username") or ""),
            first_name=str(res.get("first_name") or ""),
            bot_chat_history=bool(res.get("can_read_all_group_messages", False)),
        )
        return self._me

    async def get_input_entity(self, chat: int):
        chat = int(chat)
        if chat < -1000000000000:
            return types.InputPeerChannel(channel_id=utils.resolve_id(chat)[0], access_hash=0)
        if chat < 0:
            return types.InputPeerChat(chat_id=abs(chat))
        return types.InputPeerUser(user_id=chat, access_hash=0)

    async def get_entity(self, chat: int) -> SimpleNamespace:
        res = await self._api("getChat", json_body={"chat_id": int(chat)})
        return SimpleNamespace(
            id=int(res["id"]),
            title=str(res.get("title") or ""),
            forum=bool(res.get("is_forum", False)),
            username=str(res.get("username") or ""),
            invite_link=str(res.get("invite_link") or ""),
        )

    async def get_permissions(self, chat: int, user: Any) -> SimpleNamespace:
        uid = int(getattr(user, "id", user))
        res = await self._api("getChatMember", json_body={"chat_id": int(chat), "user_id": uid})
        status = str(res.get("status") or "")
        return SimpleNamespace(is_admin=status in ("administrator", "creator"), status=status)

    async def upload_file(self, file: Any, file_name: str | None = None) -> _UploadedBlob:
        if isinstance(file, (bytes, bytearray)):
            data = bytes(file)
        elif isinstance(file, (str, os.PathLike)):
            data = await asyncio.to_thread(Path(file).read_bytes)
        elif isinstance(file, io.IOBase) and not isinstance(file, io.BytesIO):
            data = await asyncio.to_thread(file.read)
        else:
            data = file.read()
        return _UploadedBlob(data=data, name=file_name or "file.bin")

    async def __call__(self, request: Any) -> Any:
        if isinstance(request, functions.bots.SetBotCommandsRequest):
            scope_obj = request.scope
            if isinstance(scope_obj, types.BotCommandScopeUsers):
                scope = {"type": "all_private_chats"}
            elif isinstance(scope_obj, types.BotCommandScopeChats):
                scope = {"type": "all_group_chats"}
            else:
                scope = {"type": "default"}
            cmds = [{"command": c.command, "description": c.description} for c in request.commands]
            body: dict[str, Any] = {"commands": cmds, "scope": scope}
            if request.lang_code:
                body["language_code"] = request.lang_code
            return await self._api("setMyCommands", json_body=body)

        if isinstance(request, functions.messages.CreateForumTopicRequest):
            chat_id = utils.get_peer_id(request.peer)
            body = {"chat_id": chat_id, "name": request.title}
            if getattr(request, "icon_color", None) is not None:
                body["icon_color"] = int(request.icon_color)
            res = await self._api("createForumTopic", json_body=body)
            tid = int(res["message_thread_id"])
            self._remember_topic(chat_id, tid)
            return types.Updates(
                updates=[types.UpdateMessageID(id=tid, random_id=0)],
                users=[], chats=[], date=None, seq=0,
            )

        if isinstance(request, functions.messages.EditForumTopicRequest):
            chat_id = utils.get_peer_id(request.peer)
            tid = int(request.topic_id)
            self._remember_topic(chat_id, tid)
            await self._api("editForumTopic", json_body={
                "chat_id": chat_id,
                "message_thread_id": tid,
                "name": request.title,
            })
            return types.Updates(updates=[], users=[], chats=[], date=None, seq=0)

        if isinstance(request, functions.channels.EditTitleRequest):
            chat_id = utils.get_peer_id(request.channel)
            return await self._api("setChatTitle", json_body={"chat_id": chat_id, "title": request.title})

        if isinstance(request, functions.messages.EditChatTitleRequest):
            chat_id = -abs(int(request.chat_id))
            return await self._api("setChatTitle", json_body={"chat_id": chat_id, "title": request.title})

        if isinstance(request, (functions.channels.EditPhotoRequest, functions.messages.EditChatPhotoRequest)):
            chat_id = (
                utils.get_peer_id(request.channel)
                if isinstance(request, functions.channels.EditPhotoRequest)
                else -abs(int(request.chat_id))
            )
            uploaded = request.photo.file
            name, mime, _ = _inspect_upload_source(uploaded, "image/jpeg")
            ftuple, fp = _open_upload_tuple(uploaded, name, mime)
            try:
                return await self._api("setChatPhoto", data={"chat_id": chat_id}, files={"photo": ftuple})
            finally:
                if fp is not None:
                    fp.close()

        if isinstance(request, (functions.messages.GetFullChatRequest, functions.channels.GetFullChannelRequest)):
            chat_id = (
                -abs(int(request.chat_id))
                if isinstance(request, functions.messages.GetFullChatRequest)
                else utils.get_peer_id(request.channel)
            )
            res = await self._api("getChat", json_body={"chat_id": chat_id})
            link = str(res.get("invite_link") or "")
            admin_id = int(self._me.id) if self._me is not None else 0
            exported = (
                types.ChatInviteExported(link=link, admin_id=admin_id, date=None)
                if link else types.ChatInviteEmpty()
            )
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=exported))

        if isinstance(request, functions.messages.ExportChatInviteRequest):
            chat_id = utils.get_peer_id(request.peer)
            link = await self._api("exportChatInviteLink", json_body={"chat_id": chat_id})
            admin_id = int(self._me.id) if self._me is not None else 0
            return types.ChatInviteExported(link=str(link or ""), admin_id=admin_id, date=None)

        raise NotImplementedError(f"BotApiClient does not support raw request {type(request).__name__}")

    # ======================================================================
    # Messaging & Media
    # ======================================================================
    def _reply_fields(self, chat_id: int, reply_to: int | None) -> dict[str, Any]:
        if not reply_to:
            return {}
        chat_id, reply_to = int(chat_id), int(reply_to)
        if (chat_id, reply_to) in self._known_topics:
            return {"message_thread_id": reply_to}
        if self._resolve_reply is not None:
            topic_id, reply_msg_id = self._resolve_reply(chat_id, reply_to)
            out: dict[str, Any] = {}
            if topic_id:
                out["message_thread_id"] = int(topic_id)
            if reply_msg_id:
                out["reply_parameters"] = {"message_id": int(reply_msg_id), "allow_sending_without_reply": True}
            return out
        out = {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}}
        if topic_id := self._msg_threads.get((chat_id, reply_to)):
            out["message_thread_id"] = topic_id
        return out

    def _note_sent_raw(self, raw: dict[str, Any]) -> BotSentMessage:
        sent = BotSentMessage(raw)
        if raw.get("is_topic_message") and raw.get("message_thread_id"):
            self._remember_msg_thread(sent.chat_id, sent.id, int(raw["message_thread_id"]))
        return sent

    async def send_message(
        self,
        chat: int,
        text: str,
        *,
        parse_mode: Any = None,
        reply_to: int | None = None,
        buttons: Any = None,
        silent: bool = False,
        link_preview: bool = True,
        **_: Any,
    ) -> BotSentMessage:
        chat_id = int(chat)
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": _normalize_parse_mode(parse_mode),
            "disable_notification": True if silent else None,
            "link_preview_options": {"is_disabled": True} if link_preview is False else None,
            "reply_markup": serialize_buttons(buttons) if buttons is not None else None,
            **self._reply_fields(chat_id, reply_to),
        }
        res = await self._api("sendMessage", json_body=body)
        return self._note_sent_raw(res)

    async def edit_caption(
        self,
        chat: int,
        msg_id: int,
        caption: str,
        *,
        parse_mode: Any = None,
        buttons: Any = _UNSET,
        **_: Any,
    ) -> BotSentMessage:
        body: dict[str, Any] = {
            "chat_id": int(chat),
            "message_id": int(msg_id),
            "caption": caption,
            "parse_mode": _normalize_parse_mode(parse_mode),
        }
        if buttons is None:
            body["reply_markup"] = {"inline_keyboard": []}
        elif buttons is not _UNSET:
            body["reply_markup"] = serialize_buttons(buttons)
        res = await self._api("editMessageCaption", json_body=body)
        if isinstance(res, dict):
            return self._note_sent_raw(res)
        return BotSentMessage({"message_id": int(msg_id), "chat": {"id": int(chat)}, "caption": caption})

    async def edit_message(
        self,
        chat: int,
        msg_id: int,
        text: str | None = None,
        *,
        file: Any = None,
        parse_mode: Any = None,
        buttons: Any = _UNSET,
        link_preview: bool = True,
        **_: Any,
    ) -> BotSentMessage:
        if file is not None:
            fname, fmime, fsize = _inspect_upload_source(file, "image/png")
            if self.max_upload_bytes and fsize > self.max_upload_bytes:
                raise BotApiFileTooBigError(
                    f"file size {fsize} exceeds official Telegram Bot API "
                    f"{self.max_upload_bytes // 1048576} MB upload limit"
                )
            media_obj: dict[str, Any] = {"type": "photo", "media": "attach://media"}
            if text is not None and text != "":
                media_obj["caption"] = text
                pm = _normalize_parse_mode(parse_mode)
                if pm:
                    media_obj["parse_mode"] = pm
            form_data: dict[str, Any] = {
                "chat_id": int(chat),
                "message_id": int(msg_id),
                "media": json.dumps(media_obj, ensure_ascii=False),
            }
            if buttons is None:
                form_data["reply_markup"] = json.dumps({"inline_keyboard": []})
            elif buttons is not _UNSET:
                form_data["reply_markup"] = json.dumps(serialize_buttons(buttons), ensure_ascii=False)
            upload_tuple, fp = _open_upload_tuple(file, fname, fmime)
            try:
                res = await self._api("editMessageMedia", data=form_data, files={"media": upload_tuple})
            finally:
                if fp is not None:
                    fp.close()
            if isinstance(res, dict):
                return self._note_sent_raw(res)
            return BotSentMessage({"message_id": int(msg_id), "chat": {"id": int(chat)}, "caption": text or ""})
        if text is None:
            markup_body: dict[str, Any] = {
                "chat_id": int(chat),
                "message_id": int(msg_id),
                "reply_markup": (
                    {"inline_keyboard": []}
                    if buttons in (None, _UNSET)
                    else serialize_buttons(buttons)
                ),
            }
            res = await self._api("editMessageReplyMarkup", json_body=markup_body)
            if isinstance(res, dict):
                return self._note_sent_raw(res)
            return BotSentMessage({"message_id": int(msg_id), "chat": {"id": int(chat)}})
        body: dict[str, Any] = {
            "chat_id": int(chat),
            "message_id": int(msg_id),
            "text": text,
            "parse_mode": _normalize_parse_mode(parse_mode),
            "link_preview_options": {"is_disabled": True} if link_preview is False else None,
        }
        if buttons is None:
            body["reply_markup"] = {"inline_keyboard": []}
        elif buttons is not _UNSET:
            body["reply_markup"] = serialize_buttons(buttons)
        try:
            res = await self._api("editMessageText", json_body=body)
        except errors.BadRequestError as e:
            if "no text in the message" in str(e).lower():
                return await self.edit_caption(chat, msg_id, text, parse_mode=parse_mode, buttons=buttons)
            raise
        if isinstance(res, dict):
            return self._note_sent_raw(res)
        return BotSentMessage({"message_id": int(msg_id), "chat": {"id": int(chat)}, "text": text})

    async def delete_messages(self, chat: int, message_ids: int | Iterable[int]) -> None:
        ids = [int(message_ids)] if isinstance(message_ids, int) else [int(x) for x in message_ids if x is not None]
        if not ids:
            return
        chat_id = int(chat)
        if len(ids) == 1:
            await self._api("deleteMessage", json_body={"chat_id": chat_id, "message_id": ids[0]})
            return
        for start in range(0, len(ids), 100):
            batch = ids[start:start + 100]
            try:
                await self._api("deleteMessages", json_body={"chat_id": chat_id, "message_ids": batch})
            except errors.BadRequestError:
                for mid in batch:
                    try:
                        await self._api("deleteMessage", json_body={"chat_id": chat_id, "message_id": mid})
                    except Exception:
                        pass

    async def send_file(
        self,
        chat: int,
        file: Any,
        *,
        caption: str | None = None,
        parse_mode: Any = None,
        reply_to: int | None = None,
        silent: bool = False,
        force_document: bool = False,
        voice_note: bool = False,
        supports_streaming: bool = False,
        mime_type: str | None = None,
        attributes: list | None = None,
        thumb: Any = None,
        cover: Any = None,
        buttons: Any = None,
        **_: Any,
    ) -> BotSentMessage:
        chat_id = int(chat)
        common: dict[str, Any] = {
            "chat_id": chat_id,
            "disable_notification": True if silent else None,
            "reply_markup": serialize_buttons(buttons) if buttons is not None else None,
            **self._reply_fields(chat_id, reply_to),
        }

        if isinstance(file, types.InputMediaVenue):
            body = {
                **common,
                "latitude": float(file.geo_point.lat),
                "longitude": float(file.geo_point.long),
                "title": file.title,
                "address": file.address,
            }
            return self._note_sent_raw(await self._api("sendVenue", json_body=body))

        if isinstance(file, types.InputMediaGeoPoint):
            body = {
                **common,
                "latitude": float(file.geo_point.lat),
                "longitude": float(file.geo_point.long),
            }
            return self._note_sent_raw(await self._api("sendLocation", json_body=body))

        if isinstance(file, (list, tuple)):
            items = list(file)
            if not items:
                raise ValueError("send_file album list cannot be empty")
            if len(items) == 1:
                file = items[0]
            else:
                album_caps: list[str]
                if isinstance(caption, (list, tuple)):
                    album_caps = [str(c or "") for c in caption]
                else:
                    album_caps = [str(caption or "")]
                pm = _normalize_parse_mode(parse_mode)
                fps: list[Any] = []
                files_map: dict[str, Any] = {}
                media_specs: list[dict[str, Any]] = []
                try:
                    for idx, item in enumerate(items):
                        if isinstance(item, AlbumMediaItem):
                            raw_item = item.file
                            is_video_item = item.kind == "video"
                            default_mime = item.mime_type or ("video/mp4" if is_video_item else (mime_type or "image/jpeg"))
                            iname, imime, isize = _inspect_upload_source(raw_item, default_mime)
                        else:
                            raw_item = item
                            iname, imime, isize = _inspect_upload_source(raw_item, mime_type or "image/jpeg")
                            is_video_item = imime.startswith("video/")
                        if self.max_upload_bytes and isize > self.max_upload_bytes:
                            raise BotApiFileTooBigError(
                                f"file size {isize} exceeds official Telegram Bot API "
                                f"{self.max_upload_bytes // 1048576} MB upload limit"
                            )
                        ituple, ifp = _open_upload_tuple(raw_item, iname, imime)
                        if ifp is not None:
                            fps.append(ifp)
                        key = f"video_{idx}" if is_video_item else f"photo_{idx}"
                        files_map[key] = ituple
                        if is_video_item:
                            spec: dict[str, Any] = {
                                "type": "video",
                                "media": f"attach://{key}",
                                "supports_streaming": bool(
                                    item.supports_streaming if isinstance(item, AlbumMediaItem) else supports_streaming
                                ),
                            }
                            if isinstance(item, AlbumMediaItem):
                                if item.width and item.width > 0:
                                    spec["width"] = int(item.width)
                                if item.height and item.height > 0:
                                    spec["height"] = int(item.height)
                                if item.duration is not None and item.duration >= 0:
                                    spec["duration"] = int(item.duration)
                                if item.thumb is not None:
                                    tname, tmime, _ = _inspect_upload_source(item.thumb, "image/jpeg")
                                    ttuple, tfp = _open_upload_tuple(item.thumb, tname, tmime)
                                    if tfp is not None:
                                        fps.append(tfp)
                                    tkey = f"thumb_{idx}"
                                    files_map[tkey] = ttuple
                                    spec["thumbnail"] = f"attach://{tkey}"
                                if item.cover is not None:
                                    cname, cmime, _ = _inspect_upload_source(item.cover, "image/jpeg")
                                    ctuple, cfp = _open_upload_tuple(item.cover, cname, cmime)
                                    if cfp is not None:
                                        fps.append(cfp)
                                    ckey = f"cover_{idx}"
                                    files_map[ckey] = ctuple
                                    spec["cover"] = f"attach://{ckey}"
                        else:
                            spec = {"type": "photo", "media": f"attach://{key}"}
                        cap_i = album_caps[idx] if idx < len(album_caps) else ""
                        if cap_i:
                            spec["caption"] = cap_i
                            if pm:
                                spec["parse_mode"] = pm
                        media_specs.append(spec)
                    data_album: dict[str, Any] = {
                        k: v for k, v in common.items() if k != "reply_markup"
                    }
                    data_album["media"] = json.dumps(media_specs, ensure_ascii=False)
                    res = await self._api(
                        "sendMediaGroup",
                        data=data_album,
                        files=files_map,
                        timeout=httpx.Timeout(300.0, connect=15.0),
                    )
                    rows = res if isinstance(res, list) else [res]
                    return [self._note_sent_raw(r) for r in rows if isinstance(r, dict)]
                finally:
                    for ifp in fps:
                        ifp.close()

        attrs = attributes or []
        is_sticker = any(isinstance(a, types.DocumentAttributeSticker) for a in attrs)
        name, mime, size = _inspect_upload_source(file, mime_type)
        if self.max_upload_bytes and size > self.max_upload_bytes:
            raise BotApiFileTooBigError(
                f"file size {size} exceeds official Telegram Bot API {self.max_upload_bytes // 1048576} MB upload limit"
            )

        if is_sticker:
            ftuple, fp = _open_upload_tuple(file, name, mime)
            try:
                res = await self._api(
                    "sendSticker", data=common, files={"sticker": ftuple}, timeout=httpx.Timeout(300.0, connect=15.0)
                )
                return self._note_sent_raw(res)
            finally:
                if fp is not None:
                    fp.close()

        data: dict[str, Any] = {
            **common,
            "caption": caption or None,
            "parse_mode": _normalize_parse_mode(parse_mode) if caption else None,
        }

        ext = os.path.splitext(name)[1].lower()
        is_photo = (
            not force_document
            and not voice_note
            and not supports_streaming
            and (mime in _PHOTO_MIMES or ext in _PHOTO_EXTS)
            and (self._photo_max_bytes is None or size <= self._photo_max_bytes)
        )
        is_video = (
            not force_document
            and not voice_note
            and not is_photo
            and (supports_streaming or mime.startswith("video/"))
        )

        thumb_fp = None
        cover_fp = None
        fp = None
        try:
            ftuple, fp = _open_upload_tuple(file, name, mime)
            if voice_note:
                method, field = "sendVoice", "voice"
                for a in attrs:
                    if isinstance(a, types.DocumentAttributeAudio) and getattr(a, "duration", None):
                        data["duration"] = int(round(a.duration))
                        break
                files = {field: ftuple}
            elif is_photo:
                method, field = "sendPhoto", "photo"
                files = {field: ftuple}
            elif is_video:
                method, field = "sendVideo", "video"
                if supports_streaming:
                    data["supports_streaming"] = True
                for a in attrs:
                    if isinstance(a, types.DocumentAttributeVideo):
                        if getattr(a, "duration", None):
                            data["duration"] = int(round(a.duration))
                        if getattr(a, "w", None):
                            data["width"] = int(a.w)
                        if getattr(a, "h", None):
                            data["height"] = int(a.h)
                        break
                files = {field: ftuple}
                if thumb is not None:
                    tname, tmime, _ = _inspect_upload_source(thumb, "image/jpeg")
                    ttuple, thumb_fp = _open_upload_tuple(thumb, tname, tmime)
                    files["thumbnail"] = ttuple
                if cover is not None:
                    cname, cmime, _ = _inspect_upload_source(cover, "image/jpeg")
                    ctuple, cover_fp = _open_upload_tuple(cover, cname, cmime)
                    data["cover"] = "attach://cover"
                    files["cover"] = ctuple
            else:
                method, field = "sendDocument", "document"
                files = {field: ftuple}

            try:
                res = await self._api(method, data=data, files=files, timeout=httpx.Timeout(600.0, connect=15.0))
            except errors.BadRequestError as e:
                if not (is_video and cover is not None and "cover" in str(e).lower()):
                    raise
                log.info("Bot API server rejected video cover (%s); retrying without cover", e)
                if fp is not None:
                    fp.close()
                    fp = None
                if thumb_fp is not None:
                    thumb_fp.close()
                    thumb_fp = None
                if cover_fp is not None:
                    cover_fp.close()
                    cover_fp = None
                if hasattr(file, "seek"):
                    try:
                        file.seek(0)
                    except OSError:
                        pass
                if thumb is not None and hasattr(thumb, "seek"):
                    try:
                        thumb.seek(0)
                    except OSError:
                        pass
                data.pop("cover", None)
                ftuple, fp = _open_upload_tuple(file, name, mime)
                files = {field: ftuple}
                if thumb is not None:
                    tname, tmime, _ = _inspect_upload_source(thumb, "image/jpeg")
                    ttuple, thumb_fp = _open_upload_tuple(thumb, tname, tmime)
                    files["thumbnail"] = ttuple
                res = await self._api(method, data=data, files=files, timeout=httpx.Timeout(600.0, connect=15.0))
            return self._note_sent_raw(res)
        finally:
            if fp is not None:
                fp.close()
            if thumb_fp is not None:
                thumb_fp.close()
            if cover_fp is not None:
                cover_fp.close()

    async def download_file_by_id(self, file_id: str, *, file: Any = bytes) -> bytes | str | None:
        info = await self._api("getFile", json_body={"file_id": file_id})
        file_path = str((info or {}).get("file_path") or "")
        if not file_path:
            return None

        # Self-hosted `telegram-bot-api --local` returns an absolute path on disk.
        if not self._is_official_api and os.path.isabs(file_path) and await asyncio.to_thread(os.path.isfile, file_path):
            if file is bytes:
                return await asyncio.to_thread(Path(file_path).read_bytes)
            dst = os.fspath(file)
            await asyncio.to_thread(shutil.copyfile, file_path, dst)
            return dst

        url = self._file_prefix + file_path.lstrip("/")
        http = self._ensure_http()
        if file is bytes:
            buf = io.BytesIO()
            async with http.stream("GET", url, timeout=httpx.Timeout(600.0, connect=15.0)) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise errors.RPCError(request=None, message=f"File download HTTP {r.status_code}", code=r.status_code)
                async for chunk in r.aiter_bytes():
                    buf.write(chunk)
            return buf.getvalue()

        dst = os.fspath(file)
        fp = await asyncio.to_thread(open, dst, "wb")
        try:
            async with http.stream("GET", url, timeout=httpx.Timeout(600.0, connect=15.0)) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise errors.RPCError(request=None, message=f"File download HTTP {r.status_code}", code=r.status_code)
                async for chunk in r.aiter_bytes():
                    await asyncio.to_thread(fp.write, chunk)
        finally:
            await asyncio.to_thread(fp.close)
        return dst

    # ======================================================================
    # Event registration & getUpdates long-polling loop
    # ======================================================================
    def add_event_handler(self, callback: Callable, event: Any = None) -> None:
        self._handlers.append((callback, event))

    def _spawn_handler(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._handler_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._handler_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.error("Unhandled Telegram Bot API event error", exc_info=exc)

        task.add_done_callback(_done)

    async def process_update(self, upd: dict[str, Any]) -> None:
        """Dispatch a single Bot API Update object to matching registered handlers."""
        if isinstance(raw_msg := upd.get("message"), dict):
            chat_raw = raw_msg.get("chat") or {}
            chat_id = int(chat_raw.get("id") or 0)
            if raw_msg.get("is_topic_message") and raw_msg.get("message_thread_id") and raw_msg.get("message_id"):
                self._remember_msg_thread(chat_id, int(raw_msg["message_id"]), int(raw_msg["message_thread_id"]))

            if migrate_to := raw_msg.get("migrate_to_chat_id"):
                new_id = int(migrate_to)
                if chat_id < 0 and new_id < -1000000000000:
                    channel_id = utils.resolve_id(new_id)[0]
                    raw_update = types.UpdateNewMessage(
                        message=types.MessageService(
                            id=int(raw_msg.get("message_id") or 0),
                            peer_id=types.PeerChat(abs(chat_id)),
                            date=None,
                            action=types.MessageActionChatMigrateTo(channel_id=channel_id),
                        ),
                        pts=0,
                        pts_count=0,
                    )
                    for cb, flt in list(self._handlers):
                        if isinstance(flt, events.Raw):
                            self._spawn_handler(cb(raw_update))

            ev = BotMessageEvent(self, raw_msg)
            my_id = self._me.id if self._me is not None else None
            for cb, flt in list(self._handlers):
                if not isinstance(flt, events.NewMessage):
                    continue
                if getattr(flt, "incoming", None) is True and my_id is not None and ev.sender_id == my_id:
                    continue
                if getattr(flt, "outgoing", None) is True and (my_id is None or ev.sender_id != my_id):
                    continue
                fn = getattr(flt, "func", None)
                if callable(fn) and not fn(ev):
                    continue
                self._spawn_handler(cb(ev))
            return

        if isinstance(raw_cb := upd.get("callback_query"), dict):
            raw_cb_msg = raw_cb.get("message")
            if (
                isinstance(raw_cb_msg, dict)
                and raw_cb_msg.get("is_topic_message")
                and raw_cb_msg.get("message_thread_id")
                and raw_cb_msg.get("message_id")
            ):
                cb_chat = raw_cb_msg.get("chat") or {}
                if cb_chat.get("id") is not None:
                    self._remember_msg_thread(
                        int(cb_chat["id"]), int(raw_cb_msg["message_id"]), int(raw_cb_msg["message_thread_id"])
                    )
            cb_ev = BotCallbackEvent(self, raw_cb)
            for cb, flt in list(self._handlers):
                if not isinstance(flt, events.CallbackQuery):
                    continue
                fn = getattr(flt, "func", None)
                if callable(fn) and not fn(cb_ev):
                    continue
                self._spawn_handler(cb(cb_ev))

    async def run_until_disconnected(self) -> None:
        backoff = self._poll_error_delay
        while self._connected and not self._stop_event.is_set():
            body: dict[str, Any] = {
                "timeout": self._poll_timeout,
                "allowed_updates": ["message", "callback_query"],
            }
            if self._offset is not None:
                body["offset"] = self._offset
            poll_http_timeout = httpx.Timeout(float(self._poll_timeout) + 20.0, connect=15.0)
            self._poll_req_task = asyncio.create_task(
                self._api("getUpdates", json_body=body, timeout=poll_http_timeout)
            )
            try:
                updates = await self._poll_req_task
                backoff = self._poll_error_delay
            except asyncio.CancelledError:
                if not self._connected or self._stop_event.is_set():
                    break
                raise
            except errors.FloodWaitError as e:
                await asyncio.sleep(max(1, e.seconds))
                continue
            except errors.RPCError as e:
                if getattr(e, "code", None) == 409:
                    # Webhook was re-enabled externally or another poller is shutting down.
                    log.warning("Telegram getUpdates 409 conflict (%s); clearing webhook and retrying", e)
                    try:
                        await self._api("deleteWebhook", json_body={"drop_pending_updates": False})
                    except Exception:
                        pass
                else:
                    log.warning("Telegram getUpdates RPC error (%s); retrying in %.1fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            except _RETRYABLE_HTTP_ERRORS as e:
                if not self._connected or self._stop_event.is_set():
                    break
                log.warning("Telegram getUpdates network error (%s: %s); retrying in %.1fs",
                            type(e).__name__, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            finally:
                self._poll_req_task = None

            if not isinstance(updates, list):
                await asyncio.sleep(0)
                continue
            try:
                for upd in updates:
                    if not isinstance(upd, dict):
                        continue
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        if self._offset is not None and uid < self._offset:
                            continue
                        self._offset = uid + 1
                    await self.process_update(upd)
            finally:
                await self._flush_offset()
            await asyncio.sleep(0)
