"""Lightweight Telethon optional-import suppressor and pure-stdlib Bot-only stub.

- In MTProto mode (`TG_API_ID` + `TG_API_HASH`), `suppress_telethon_optional_imports()`
  prevents `telethon.client.downloads` / `uploads` from eagerly importing `aiohttp` and
  `PIL` at startup, while keeping lazy on-demand loading if `_resize_photo_if_needed`
  or `_download_web_document` is ever called.
- In Bot-only HTTP mode (no `TG_API_ID` / `TG_API_HASH`), `install_botonly_telethon_stub()`
  populates `sys.modules` with minimal `__slots__`-backed pure-stdlib stubs covering
  every Telethon symbol imported across `bridge/`, avoiding the ~28 MiB `telethon` +
  `cryptg` import altogether.
"""
from __future__ import annotations

import contextlib
import functools
import importlib.abc
import importlib.machinery
import os
import re
import struct
import sys
import types as pytypes
from collections import deque
from html import escape
from html.parser import HTMLParser
from typing import Any, Iterator

LAYER = 233


# ---------------------------------------------------------------------------
# MTProto mode: suppress eager optional imports (PIL / aiohttp) in Telethon
# ---------------------------------------------------------------------------
def _patch_telethon_uploads_pil() -> None:
    uploads = sys.modules.get("telethon.client.uploads")
    if uploads is None:
        return
    orig = getattr(uploads, "_resize_photo_if_needed", None)
    if orig is None or getattr(orig, "_bridge_lazy_pil", False):
        return

    @functools.wraps(orig)
    def _lazy_resize_photo_if_needed(
        file: Any,
        is_image: Any,
        width: int = 2560,
        height: int = 2560,
        background: tuple[int, int, int] = (255, 255, 255),
    ) -> Any:
        if is_image and getattr(uploads, "PIL", None) is None:
            try:
                import PIL
                import PIL.Image
                from .mem import configure_pil_plugins

                configure_pil_plugins()
                uploads.PIL = PIL
            except ImportError:
                pass
        return orig(file, is_image, width=width, height=height, background=background)

    _lazy_resize_photo_if_needed._bridge_lazy_pil = True  # type: ignore[attr-defined]
    uploads._resize_photo_if_needed = _lazy_resize_photo_if_needed


def _patch_telethon_downloads_aiohttp() -> None:
    downloads = sys.modules.get("telethon.client.downloads")
    if downloads is None:
        return
    cls = getattr(downloads, "DownloadMethods", None)
    if cls is None:
        return
    raw = cls.__dict__.get("_download_web_document")
    if raw is None:
        return
    func = raw.__func__ if isinstance(raw, classmethod) else raw
    if getattr(func, "_bridge_lazy_aiohttp", False):
        return

    @functools.wraps(func)
    async def _lazy_download_web_document(cls_arg: Any, web: Any, file: Any, progress_callback: Any) -> Any:
        if getattr(downloads, "aiohttp", None) is None:
            try:
                import aiohttp

                downloads.aiohttp = aiohttp
            except ImportError:
                pass
        return await func(cls_arg, web, file, progress_callback)

    _lazy_download_web_document._bridge_lazy_aiohttp = True  # type: ignore[attr-defined]
    cls._download_web_document = classmethod(_lazy_download_web_document)


@contextlib.contextmanager
def suppress_telethon_optional_imports(*, allow_aiohttp: bool = False) -> Iterator[None]:
    """Suppress Telethon's eager `PIL` (and optionally `aiohttp`) imports during import."""
    if "telethon" in sys.modules:
        _patch_telethon_uploads_pil()
        if not allow_aiohttp:
            _patch_telethon_downloads_aiohttp()
        yield
        return

    blocked = ["PIL", "PIL.Image"]
    if not allow_aiohttp:
        blocked.append("aiohttp")

    injected: list[str] = []
    for name in blocked:
        if name not in sys.modules:
            sys.modules[name] = None  # type: ignore[assignment]
            injected.append(name)
    try:
        yield
    finally:
        for name in injected:
            if sys.modules.get(name) is None:
                sys.modules.pop(name, None)
        _patch_telethon_uploads_pil()
        if not allow_aiohttp:
            _patch_telethon_downloads_aiohttp()


# ---------------------------------------------------------------------------
# Bot-only mode: lightweight pure-stdlib Telethon stub
# ---------------------------------------------------------------------------
class _TLObject:
    """Minimal `__slots__`-backed base class mimicking `telethon.tl.TLObject`."""

    __slots__ = ()
    _fields: tuple[str, ...] = ()
    _defaults: dict[str, Any] = {}
    CONSTRUCTOR_ID: int = 0
    SUBCLASS_OF_ID: int = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        fields = self._fields
        defaults = self._defaults
        for f in fields:
            setattr(self, f, defaults.get(f))
        if len(args) > len(fields):
            raise TypeError(f"{type(self).__name__}() takes at most {len(fields)} positional arguments ({len(args)} given)")
        for f, val in zip(fields, args, strict=False):
            setattr(self, f, val)
        for k, val in kwargs.items():
            if k in fields:
                setattr(self, k, val)

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return NotImplemented
        return all(getattr(self, f) == getattr(other, f) for f in self._fields)

    def __repr__(self) -> str:
        parts = ", ".join(f"{f}={getattr(self, f)!r}" for f in self._fields)
        return f"{type(self).__name__}({parts})"


class _DynamicTLObject(_TLObject):
    """Fallback `__slots__`-backed TL object for unexpected dynamically looked-up names."""

    __slots__ = ("_attrs",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        attrs = dict(kwargs)
        if args:
            attrs["_args"] = args
        object.__setattr__(self, "_attrs", attrs)

    def __getattr__(self, name: str) -> Any:
        attrs = object.__getattribute__(self, "_attrs")
        if name in attrs:
            return attrs[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        object.__getattribute__(self, "_attrs")[name] = value

    def __eq__(self, other: object) -> bool:
        if type(self) is not type(other):
            return NotImplemented
        return object.__getattribute__(self, "_attrs") == object.__getattribute__(other, "_attrs")

    def __repr__(self) -> str:
        attrs = object.__getattribute__(self, "_attrs")
        parts = ", ".join(f"{k}={v!r}" for k, v in attrs.items())
        return f"{type(self).__name__}({parts})"


class _TLRequest(_TLObject):
    __slots__ = ()


def _make_tl(
    name: str,
    fields: tuple[str, ...] = (),
    *,
    defaults: dict[str, Any] | None = None,
    base: type[_TLObject] = _TLObject,
    subclass_of_id: int = 0,
) -> type[_TLObject]:
    ns: dict[str, Any] = {
        "__slots__": fields,
        "_fields": fields,
        "_defaults": defaults or {},
    }
    if subclass_of_id:
        ns["SUBCLASS_OF_ID"] = subclass_of_id
    return type(name, (base,), ns)


def _build_errors_module() -> pytypes.ModuleType:
    mod = pytypes.ModuleType("telethon.errors")

    class RPCError(Exception):
        code: int | None = None
        message: str | None = None

        def __init__(self, request: Any = None, message: str | None = None, code: int | None = None) -> None:
            cls = type(self)
            self.request = request
            self.code = cls.code if code is None else code
            self.message = (cls.message or "") if message is None else message
            super().__init__(f"RPCError {self.code}: {self.message}")

    class InvalidDCError(RPCError):
        code = 303
        message = "ERROR_SEE_OTHER"

    class BadRequestError(RPCError):
        code = 400
        message = "BAD_REQUEST"

    class UnauthorizedError(RPCError):
        code = 401
        message = "UNAUTHORIZED"

    class ForbiddenError(RPCError):
        code = 403
        message = "FORBIDDEN"

    class NotFoundError(RPCError):
        code = 404
        message = "NOT_FOUND"

    class AuthKeyError(RPCError):
        code = 406
        message = "AUTH_KEY"

    class FloodError(RPCError):
        code = 420
        message = "FLOOD"

    class ServerError(RPCError):
        code = 500
        message = "INTERNAL"

    class TimedOutError(RPCError):
        code = 503
        message = "Timeout"

    class FloodWaitError(FloodError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.seconds = int(capture or 0)
            super().__init__(request=request, message=f"A wait of {self.seconds} seconds is required", code=420)

    class FloodPremiumWaitError(FloodError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.seconds = int(capture or 0)
            super().__init__(request=request, message=f"A wait of {self.seconds} seconds is required", code=420)

    class SlowModeWaitError(FloodError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.seconds = int(capture or 0)
            super().__init__(request=request, message=f"A wait of {self.seconds} seconds is required", code=420)

    class FileMigrateError(InvalidDCError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.new_dc = int(capture or 0)
            super().__init__(request=request, message=f"The file to be accessed is currently stored in DC {self.new_dc}", code=303)

    class InterdcCallErrorError(ServerError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.dc = int(capture or 0)
            super().__init__(request=request, message=f"Interdc {self.dc} call error", code=500)

    class InterdcCallRichErrorError(ServerError):
        def __init__(self, request: Any = None, capture: int = 0) -> None:
            self.dc = int(capture or 0)
            super().__init__(request=request, message=f"Interdc {self.dc} call rich error", code=500)

    # Common non-RPC errors
    class InvalidBufferError(Exception):
        pass

    class TypeNotFoundError(Exception):
        pass

    class ReadCancelledError(Exception):
        pass

    class SecurityError(Exception):
        pass

    class AuthKeyNotFound(Exception):
        pass

    class BadMessageError(Exception):
        pass

    class MultiError(Exception):
        pass

    exports: dict[str, Any] = {
        "RPCError": RPCError,
        "InvalidDCError": InvalidDCError,
        "BadRequestError": BadRequestError,
        "UnauthorizedError": UnauthorizedError,
        "ForbiddenError": ForbiddenError,
        "NotFoundError": NotFoundError,
        "AuthKeyError": AuthKeyError,
        "FloodError": FloodError,
        "ServerError": ServerError,
        "TimedOutError": TimedOutError,
        "FloodWaitError": FloodWaitError,
        "FloodPremiumWaitError": FloodPremiumWaitError,
        "SlowModeWaitError": SlowModeWaitError,
        "FileMigrateError": FileMigrateError,
        "InterdcCallErrorError": InterdcCallErrorError,
        "InterdcCallRichErrorError": InterdcCallRichErrorError,
        "InvalidBufferError": InvalidBufferError,
        "TypeNotFoundError": TypeNotFoundError,
        "ReadCancelledError": ReadCancelledError,
        "SecurityError": SecurityError,
        "AuthKeyNotFound": AuthKeyNotFound,
        "BadMessageError": BadMessageError,
        "MultiError": MultiError,
    }

    bad_request_names = (
        ("BotInlineDisabledError", "BOT_INLINE_DISABLED"),
        ("ChannelPrivateError", "CHANNEL_PRIVATE"),
        ("ChatAdminRequiredError", "CHAT_ADMIN_REQUIRED"),
        ("ChatIdInvalidError", "CHAT_ID_INVALID"),
        ("ChatNotModifiedError", "CHAT_NOT_MODIFIED"),
        ("FileReferenceExpiredError", "FILE_REFERENCE_EXPIRED"),
        ("FilerefUpgradeNeededError", "FILEREF_UPGRADE_NEEDED"),
        ("MediaCaptionTooLongError", "MEDIA_CAPTION_TOO_LONG"),
        ("MessageNotModifiedError", "MESSAGE_NOT_MODIFIED"),
        ("PasswordHashInvalidError", "PASSWORD_HASH_INVALID"),
        ("PeerIdInvalidError", "PEER_ID_INVALID"),
        ("PhoneCodeExpiredError", "PHONE_CODE_EXPIRED"),
        ("PhoneCodeInvalidError", "PHONE_CODE_INVALID"),
        ("PhoneNumberBannedError", "PHONE_NUMBER_BANNED"),
        ("PhoneNumberInvalidError", "PHONE_NUMBER_INVALID"),
        ("SendCodeUnavailableError", "SEND_CODE_UNAVAILABLE"),
        ("TopicDeletedError", "TOPIC_DELETED"),
    )
    for cls_name, msg in bad_request_names:
        exports[cls_name] = type(cls_name, (BadRequestError,), {"message": msg})

    forbidden_names = (
        ("ChatSendInlineForbiddenError", "CHAT_SEND_INLINE_FORBIDDEN"),
        ("ChatWriteForbiddenError", "CHAT_WRITE_FORBIDDEN"),
        ("MessageDeleteForbiddenError", "MESSAGE_DELETE_FORBIDDEN"),
    )
    for cls_name, msg in forbidden_names:
        exports[cls_name] = type(cls_name, (ForbiddenError,), {"message": msg})

    exports["SessionPasswordNeededError"] = type(
        "SessionPasswordNeededError", (UnauthorizedError,), {"message": "SESSION_PASSWORD_NEEDED"},
    )
    exports["RpcCallFailError"] = type("RpcCallFailError", (ServerError,), {"message": "RPC_CALL_FAIL"})
    exports["RpcMcgetFailError"] = type("RpcMcgetFailError", (ServerError,), {"message": "RPC_MCGET_FAIL"})

    mod.__dict__.update(exports)

    def _getattr(name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        cls = type(name, (RPCError,), {"message": name})
        setattr(mod, name, cls)
        return cls

    mod.__getattr__ = _getattr  # type: ignore[attr-defined]
    return mod


def _build_types_module() -> tuple[pytypes.ModuleType, pytypes.ModuleType]:
    mod = pytypes.ModuleType("telethon.tl.types")
    upload_mod = pytypes.ModuleType("telethon.tl.types.upload")
    upload_mod.FileCdnRedirect = _make_tl(
        "FileCdnRedirect",
        ("dc_id", "file_token", "encryption_key", "encryption_iv", "file_hashes"),
    )
    mod.upload = upload_mod  # type: ignore[attr-defined]

    defs: list[tuple[str, tuple[str, ...], dict[str, Any] | None, int]] = [
        # Peers & InputPeers
        ("PeerUser", ("user_id",), None, 0),
        ("PeerChat", ("chat_id",), None, 0),
        ("PeerChannel", ("channel_id",), None, 0),
        ("InputPeerUser", ("user_id", "access_hash"), {"access_hash": 0}, 0),
        ("InputPeerChat", ("chat_id",), None, 0),
        ("InputPeerChannel", ("channel_id", "access_hash"), {"access_hash": 0}, 0),
        ("InputPeerSelf", (), None, 0),
        ("InputUserSelf", (), None, 0),
        # Users / Chats
        ("User", ("id", "first_name", "last_name", "username", "bot", "photo"), None, 0),
        ("UserEmpty", ("id",), None, 0),
        ("Chat", ("id", "title", "photo"), None, 0),
        ("ChatEmpty", ("id",), None, 0),
        ("ChatForbidden", ("id", "title"), None, 0),
        ("Channel", ("id", "title", "username", "photo", "forum"), None, 0),
        ("ChannelForbidden", ("id", "title"), None, 0),
        ("ChatInviteEmpty", (), None, 0),
        ("ChatInviteExported", ("link", "admin_id", "date", "revoked", "permanent", "request_needed", "title", "expire_date", "usage_limit", "usage"), None, 0),
        # Bot commands
        ("BotCommand", ("command", "description"), None, 0),
        ("BotCommandScopeDefault", (), None, 0),
        ("BotCommandScopeUsers", (), None, 0),
        ("BotCommandScopeChats", (), None, 0),
        # Keyboards & Buttons (Telethon 1.46+ schema)
        ("KeyboardButtonStyle", ("bg_primary", "bg_danger", "bg_success", "icon"), None, 0),
        ("InlineButtonTypeCallback", ("data",), None, 0),
        ("InlineButtonTypeUrl", ("url",), None, 0),
        ("InlineButtonTypeSwitchInline", ("query", "same_peer"), {"query": "", "same_peer": False}, 0),
        ("InlineButtonTypeBuy", (), None, 0),
        ("InlineButtonTypeGame", (), None, 0),
        ("InputInlineButtonTypeUrlAuth", ("url", "bot", "request_write_access", "fwd_text"), None, 0),
        ("KeyboardInlineButton", ("text", "type", "style"), None, 0),
        ("ButtonTypeDefault", (), None, 0),
        ("ButtonTypeSimpleWebView", ("url",), None, 0),
        ("ButtonTypeRequestPhone", (), None, 0),
        ("ButtonTypeRequestGeoLocation", (), None, 0),
        ("ButtonTypeRequestPoll", ("quiz",), {"quiz": False}, 0),
        ("KeyboardButton", ("text", "type", "style"), None, 0),
        ("KeyboardButtonRow", ("buttons",), {"buttons": ()}, 0),
        ("ReplyKeyboardMarkup", ("rows", "resize", "single_use", "selective", "persistent", "placeholder"), {"rows": ()}, 0),
        ("ReplyKeyboardHide", ("selective",), None, 0),
        ("ReplyKeyboardForceReply", ("single_use", "selective", "placeholder"), None, 0),
        # Entities
        ("MessageEntityBold", ("offset", "length"), None, 0),
        ("MessageEntityItalic", ("offset", "length"), None, 0),
        ("MessageEntityUnderline", ("offset", "length"), None, 0),
        ("MessageEntityStrike", ("offset", "length"), None, 0),
        ("MessageEntitySpoiler", ("offset", "length"), None, 0),
        ("MessageEntityCode", ("offset", "length"), None, 0),
        ("MessageEntityPre", ("offset", "length", "language"), {"language": ""}, 0),
        ("MessageEntityTextUrl", ("offset", "length", "url"), {"url": ""}, 0),
        ("MessageEntityUrl", ("offset", "length"), None, 0),
        ("MessageEntityEmail", ("offset", "length"), None, 0),
        ("MessageEntityBlockquote", ("offset", "length", "collapsed"), {"collapsed": None}, 0),
        ("MessageEntityCustomEmoji", ("offset", "length", "document_id"), None, 0),
        ("MessageEntityMentionName", ("offset", "length", "user_id"), None, 0),
        (
            "MessageEntityFormattedDate",
            ("offset", "length", "date", "relative", "day_of_week", "short_date", "long_date", "short_time", "long_time"),
            {
                "relative": False,
                "day_of_week": False,
                "short_date": False,
                "long_date": False,
                "short_time": False,
                "long_time": False,
            },
            0,
        ),
        # Media & Documents
        ("Photo", ("id", "access_hash", "file_reference", "date", "sizes", "dc_id"), None, 0),
        ("PhotoEmpty", ("id",), None, 0),
        ("InputPhoto", ("id", "access_hash", "file_reference"), {"file_reference": b""}, 0x846363E0),
        ("InputPhotoEmpty", (), None, 0x846363E0),
        ("InputMediaPhoto", ("id", "spoiler", "ttl_seconds"), None, 0),
        ("InputChatUploadedPhoto", ("file", "video", "video_start_ts", "video_emoji_markup"), None, 0),
        ("Document", ("id", "access_hash", "file_reference", "date", "mime_type", "size", "dc_id", "attributes"), {"attributes": ()}, 0),
        ("DocumentAttributeAudio", ("duration", "voice", "title", "performer", "waveform"), {"voice": False}, 0),
        ("DocumentAttributeFilename", ("file_name",), None, 0),
        ("DocumentAttributeImageSize", ("w", "h"), None, 0),
        ("DocumentAttributeSticker", ("alt", "stickerset", "mask", "mask_coords"), {"mask": False}, 0),
        ("DocumentAttributeVideo", ("duration", "w", "h", "round_message", "supports_streaming", "nosound", "preload_prefix_size", "video_start_ts", "video_codec"), {"round_message": False, "supports_streaming": False}, 0),
        ("InputStickerSetEmpty", (), None, 0),
        ("InputFile", ("id", "parts", "name", "md5_checksum"), None, 0),
        ("InputFileBig", ("id", "parts", "name"), None, 0),
        ("InputDocumentFileLocation", ("id", "access_hash", "file_reference", "thumb_size"), {"thumb_size": ""}, 0),
        ("GeoPoint", ("long", "lat", "access_hash", "accuracy_radius"), {"access_hash": 0}, 0),
        ("InputGeoPoint", ("lat", "long", "accuracy_radius"), None, 0),
        ("InputMediaGeoPoint", ("geo_point",), None, 0),
        ("InputMediaVenue", ("geo_point", "title", "address", "provider", "venue_id", "venue_type"), {"provider": "", "venue_id": "", "venue_type": ""}, 0),
        ("InputMediaUploadedDocument", ("file", "mime_type", "attributes", "nosound_video", "force_file", "spoiler", "thumb", "stickers", "video_cover", "video_timestamp", "ttl_seconds"), {"attributes": ()}, 0),
        ("InputMediaUploadedPhoto", ("file", "spoiler", "stickers", "ttl_seconds"), None, 0),
        ("MessageMediaDocument", ("document", "nopremium", "spoiler", "video", "round", "voice", "alt_documents", "ttl_seconds"), None, 0),
        ("MessageMediaPhoto", ("photo", "spoiler", "ttl_seconds"), None, 0),
        ("MessageMediaDice", ("value", "emoticon"), None, 0),
        ("MessageMediaGeo", ("geo",), None, 0),
        ("MessageMediaGeoLive", ("geo", "period", "heading", "proximity_notification_radius"), {"period": 0}, 0),
        ("MessageMediaVenue", ("geo", "title", "address", "provider", "venue_id", "venue_type"), None, 0),
        ("MessageMediaWebPage", ("webpage", "force_large_media", "force_small_media", "manual", "safe"), None, 0),
        ("MessageMediaEmpty", (), None, 0),
        # Inline message IDs
        ("InputBotInlineMessageID", ("dc_id", "id", "access_hash"), None, 0),
        ("InputBotInlineMessageID64", ("dc_id", "owner_id", "id", "access_hash"), None, 0),
        # Actions, Messages, Updates
        ("MessageService", ("id", "peer_id", "date", "action", "out", "mentioned", "media_unread", "silent", "post", "legacy", "from_id", "reply_to", "ttl_period"), None, 0),
        ("MessageActionChatAddUser", ("users",), {"users": ()}, 0),
        ("MessageActionChatCreate", ("title", "users"), {"users": ()}, 0),
        ("MessageActionChatEditPhoto", ("photo",), None, 0),
        ("MessageActionChatEditTitle", ("title",), None, 0),
        ("MessageActionChatMigrateTo", ("channel_id",), None, 0),
        ("MessageActionTopicCreate", ("title", "icon_color", "icon_emoji_id"), None, 0),
        ("MessageActionTopicEdit", ("title", "icon_emoji_id", "closed", "hidden"), None, 0),
        ("SendMessageCancelAction", (), None, 0),
        ("UpdateBotInlineSend", ("user_id", "query", "id", "geo", "msg_id"), None, 0),
        ("UpdateChannelUserTyping", ("channel_id", "from_id", "action", "top_msg_id"), None, 0),
        ("UpdateChatUserTyping", ("chat_id", "from_id", "action"), None, 0),
        ("UpdateMessageID", ("id", "random_id"), {"random_id": 0}, 0),
        ("UpdateNewMessage", ("message", "pts", "pts_count"), {"pts": 0, "pts_count": 0}, 0),
        ("Updates", ("updates", "users", "chats", "date", "seq"), {"updates": (), "users": (), "chats": (), "seq": 0}, 0),
    ]
    for cls_name, fields, defaults, sub_id in defs:
        setattr(mod, cls_name, _make_tl(cls_name, fields, defaults=defaults, subclass_of_id=sub_id))

    def _types_getattr(name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        cls = type(name, (_DynamicTLObject,), {"__slots__": ()})
        setattr(mod, name, cls)
        return cls

    mod.__getattr__ = _types_getattr  # type: ignore[attr-defined]
    return mod, upload_mod


def _build_functions_modules() -> dict[str, pytypes.ModuleType]:
    fn_mod = pytypes.ModuleType("telethon.tl.functions")
    fn_mod.InvokeWithLayerRequest = _make_tl("InvokeWithLayerRequest", ("layer", "query"), base=_TLRequest)
    fn_mod.InvokeWithoutUpdatesRequest = _make_tl("InvokeWithoutUpdatesRequest", ("query",), base=_TLRequest)

    sub_specs: dict[str, list[tuple[str, tuple[str, ...]]]] = {
        "bots": [
            ("SetBotCommandsRequest", ("scope", "lang_code", "commands")),
        ],
        "channels": [
            ("EditPhotoRequest", ("channel", "photo")),
            ("EditTitleRequest", ("channel", "title")),
            ("GetFullChannelRequest", ("channel",)),
            ("InviteToChannelRequest", ("channel", "users")),
        ],
        "messages": [
            ("AddChatUserRequest", ("chat_id", "user_id", "fwd_limit")),
            ("CreateChatRequest", ("users", "title", "ttl_period")),
            ("CreateForumTopicRequest", ("peer", "title", "icon_color", "icon_emoji_id", "random_id", "send_as")),
            ("EditChatPhotoRequest", ("chat_id", "photo")),
            ("EditChatTitleRequest", ("chat_id", "title")),
            ("EditForumTopicRequest", ("peer", "topic_id", "title", "icon_emoji_id", "closed", "hidden")),
            ("EditInlineBotMessageRequest", ("id", "no_webpage", "invert_media", "message", "media", "reply_markup", "entities")),
            ("ExportChatInviteRequest", ("peer", "legacy_revoke_permanent", "request_needed", "expire_date", "usage_limit", "title", "subscription_pricing")),
            ("GetFullChatRequest", ("chat_id",)),
            ("UploadMediaRequest", ("peer", "media")),
        ],
        "upload": [
            ("GetFileRequest", ("location", "offset", "limit", "precise", "cdn_supported")),
            ("SaveBigFilePartRequest", ("file_id", "file_part", "file_total_parts", "bytes")),
            ("SaveFilePartRequest", ("file_id", "file_part", "bytes")),
        ],
    }

    mods: dict[str, pytypes.ModuleType] = {"telethon.tl.functions": fn_mod}

    def _make_sub_getattr(sub_mod: pytypes.ModuleType):
        def _getattr(name: str) -> Any:
            if name.startswith("__") and name.endswith("__"):
                raise AttributeError(name)
            cls = type(name, (_DynamicTLObject,), {"__slots__": ()})
            setattr(sub_mod, name, cls)
            return cls

        return _getattr

    for sub_name, classes in sub_specs.items():
        full_name = f"telethon.tl.functions.{sub_name}"
        sub = pytypes.ModuleType(full_name)
        for cls_name, fields in classes:
            setattr(sub, cls_name, _make_tl(cls_name, fields, base=_TLRequest))
        sub.__getattr__ = _make_sub_getattr(sub)  # type: ignore[attr-defined]
        setattr(fn_mod, sub_name, sub)
        mods[full_name] = sub

    def _fn_getattr(name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if name.endswith("Request"):
            cls = type(name, (_DynamicTLObject,), {"__slots__": ()})
            setattr(fn_mod, name, cls)
            return cls
        sub = pytypes.ModuleType(f"telethon.tl.functions.{name}")
        sub.__getattr__ = _make_sub_getattr(sub)  # type: ignore[attr-defined]
        setattr(fn_mod, name, sub)
        sys.modules[sub.__name__] = sub
        return sub

    fn_mod.__getattr__ = _fn_getattr  # type: ignore[attr-defined]
    return mods


def _build_helpers_module() -> pytypes.ModuleType:
    mod = pytypes.ModuleType("telethon.helpers")

    def add_surrogate(text: str) -> str:
        return "".join(
            "".join(chr(y) for y in struct.unpack("<HH", x.encode("utf-16le")))
            if 0x10000 <= ord(x) <= 0x10FFFF
            else x
            for x in text
        )

    def del_surrogate(text: str) -> str:
        return text.encode("utf-16", "surrogatepass").decode("utf-16")

    def within_surrogate(text: str, index: int, *, length: int | None = None) -> bool:
        if length is None:
            length = len(text)
        return (
            1 < index < length
            and "\ud800" <= text[index - 1] <= "\udbff"
            and "\ud800" <= text[index] <= "\udfff"
        )

    def strip_text(text: str, entities: list[Any]) -> str:
        if not entities:
            return text.strip()
        len_ori = len(text)
        text = text.lstrip()
        left_offset = len_ori - len(text)
        text = text.rstrip()
        len_final = len(text)
        for i in reversed(range(len(entities))):
            e = entities[i]
            if e.length == 0:
                del entities[i]
                continue
            if e.offset + e.length > left_offset:
                if e.offset >= left_offset:
                    e.offset -= left_offset
                else:
                    e.length = e.offset + e.length - left_offset
                    e.offset = 0
            else:
                del entities[i]
                continue
            if e.offset + e.length <= len_final:
                continue
            if e.offset >= len_final:
                del entities[i]
            else:
                e.length = len_final - e.offset
        return text

    def generate_random_long(signed: bool = True) -> int:
        return int.from_bytes(os.urandom(8), signed=signed, byteorder="little")

    mod.add_surrogate = add_surrogate  # type: ignore[attr-defined]
    mod.del_surrogate = del_surrogate  # type: ignore[attr-defined]
    mod.within_surrogate = within_surrogate  # type: ignore[attr-defined]
    mod.strip_text = strip_text  # type: ignore[attr-defined]
    mod.generate_random_long = generate_random_long  # type: ignore[attr-defined]
    return mod


def _build_html_module(types_mod: pytypes.ModuleType, helpers_mod: pytypes.ModuleType) -> pytypes.ModuleType:
    mod = pytypes.ModuleType("telethon.extensions.html")

    add_surrogate = helpers_mod.add_surrogate
    del_surrogate = helpers_mod.del_surrogate
    within_surrogate = helpers_mod.within_surrogate
    strip_text = helpers_mod.strip_text

    MessageEntityBold = types_mod.MessageEntityBold
    MessageEntityItalic = types_mod.MessageEntityItalic
    MessageEntityCode = types_mod.MessageEntityCode
    MessageEntityPre = types_mod.MessageEntityPre
    MessageEntityEmail = types_mod.MessageEntityEmail
    MessageEntityUrl = types_mod.MessageEntityUrl
    MessageEntityTextUrl = types_mod.MessageEntityTextUrl
    MessageEntityMentionName = types_mod.MessageEntityMentionName
    MessageEntityUnderline = types_mod.MessageEntityUnderline
    MessageEntityStrike = types_mod.MessageEntityStrike
    MessageEntityBlockquote = types_mod.MessageEntityBlockquote
    MessageEntityCustomEmoji = types_mod.MessageEntityCustomEmoji
    MessageEntitySpoiler = types_mod.MessageEntitySpoiler

    class HTMLToTelegramParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.text = ""
            self.entities: list[Any] = []
            self._building_entities: dict[str, Any] = {}
            self._open_tags: deque[str] = deque()
            self._open_tags_meta: deque[Any] = deque()

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self._open_tags.appendleft(tag)
            self._open_tags_meta.appendleft(None)
            a = dict(attrs)
            entity_type = None
            args: dict[str, Any] = {}
            if tag in ("strong", "b"):
                entity_type = MessageEntityBold
            elif tag in ("em", "i"):
                entity_type = MessageEntityItalic
            elif tag == "u":
                entity_type = MessageEntityUnderline
            elif tag in ("del", "s"):
                entity_type = MessageEntityStrike
            elif tag == "tg-spoiler":
                entity_type = MessageEntitySpoiler
            elif tag == "blockquote":
                entity_type = MessageEntityBlockquote
                if "expandable" in a:
                    args["collapsed"] = True
            elif tag == "code":
                try:
                    pre = self._building_entities["pre"]
                    cls_attr = a.get("class")
                    if cls_attr and cls_attr.startswith("language-"):
                        pre.language = cls_attr[len("language-"):]
                except KeyError:
                    entity_type = MessageEntityCode
            elif tag == "pre":
                entity_type = MessageEntityPre
                args["language"] = ""
            elif tag == "a":
                url = a.get("href")
                if url is None:
                    return
                if url.startswith("mailto:"):
                    url = url[len("mailto:"):]
                    entity_type = MessageEntityEmail
                elif self.get_starttag_text() == url:
                    entity_type = MessageEntityUrl
                else:
                    entity_type = MessageEntityTextUrl
                    args["url"] = del_surrogate(url)
                    url = None
                self._open_tags_meta.popleft()
                self._open_tags_meta.appendleft(url)
            elif tag == "tg-emoji":
                try:
                    emoji_id = int(a.get("emoji-id") or "")
                except ValueError:
                    return
                entity_type = MessageEntityCustomEmoji
                args["document_id"] = emoji_id

            if entity_type and tag not in self._building_entities:
                self._building_entities[tag] = entity_type(offset=len(self.text), length=0, **args)

        def handle_data(self, text: str) -> None:
            previous_tag = self._open_tags[0] if self._open_tags else ""
            if previous_tag == "a":
                url = self._open_tags_meta[0]
                if url:
                    text = url
            for entity in self._building_entities.values():
                entity.length += len(text)
            self.text += text

        def handle_endtag(self, tag: str) -> None:
            try:
                self._open_tags.popleft()
                self._open_tags_meta.popleft()
            except IndexError:
                pass
            entity = self._building_entities.pop(tag, None)
            if entity:
                self.entities.append(entity)

    def parse(text: str) -> tuple[str, list[Any]]:
        if not text:
            return text, []
        parser = HTMLToTelegramParser()
        parser.feed(add_surrogate(text))
        clean = strip_text(parser.text, parser.entities)
        parser.entities.reverse()
        parser.entities.sort(key=lambda e: e.offset)
        return del_surrogate(clean), parser.entities

    entity_to_formatter: dict[type, Any] = {
        MessageEntityBold: ("<strong>", "</strong>"),
        MessageEntityItalic: ("<em>", "</em>"),
        MessageEntityCode: ("<code>", "</code>"),
        MessageEntityUnderline: ("<u>", "</u>"),
        MessageEntityStrike: ("<del>", "</del>"),
        MessageEntitySpoiler: ("<tg-spoiler>", "</tg-spoiler>"),
        MessageEntityBlockquote: lambda e, _: (
            "<blockquote expandable>" if getattr(e, "collapsed", False) else "<blockquote>",
            "</blockquote>",
        ),
        MessageEntityPre: lambda e, _: (
            f"<pre>\n    <code class='language-{e.language}'>\n        ",
            "\n    </code>\n</pre>",
        ),
        MessageEntityEmail: lambda _, t: (f'<a href="mailto:{t}">', "</a>"),
        MessageEntityUrl: lambda _, t: (f'<a href="{t}">', "</a>"),
        MessageEntityTextUrl: lambda e, _: (f'<a href="{escape(e.url)}">', "</a>"),
        MessageEntityMentionName: lambda e, _: (f'<a href="tg://user?id={e.user_id}">', "</a>"),
        MessageEntityCustomEmoji: lambda e, _: (f'<tg-emoji emoji-id="{e.document_id}">', "</tg-emoji>"),
    }

    def unparse(text: str, entities: Any) -> str:
        if not text:
            return text
        if not entities:
            return escape(text)
        if isinstance(entities, _TLObject):
            entities = (entities,)
        surr = add_surrogate(text)
        insert_at: list[tuple[int, int, str]] = []
        for i, entity in enumerate(entities):
            s = entity.offset
            e = entity.offset + entity.length
            delim = entity_to_formatter.get(type(entity))
            if delim:
                if callable(delim):
                    delim = delim(entity, surr[s:e])
                insert_at.append((s, i, delim[0]))
                insert_at.append((e, -i, delim[1]))
        insert_at.sort(key=lambda t: (t[0], t[1]))
        next_bound = len(surr)
        while insert_at:
            at, _, what = insert_at.pop()
            while within_surrogate(surr, at):
                at += 1
            surr = surr[:at] + what + escape(surr[at:next_bound]) + surr[next_bound:]
            next_bound = at
        surr = escape(surr[:next_bound]) + surr[next_bound:]
        return del_surrogate(surr)

    mod.HTMLToTelegramParser = HTMLToTelegramParser  # type: ignore[attr-defined]
    mod.parse = parse  # type: ignore[attr-defined]
    mod.unparse = unparse  # type: ignore[attr-defined]
    return mod


def _build_utils_module(types_mod: pytypes.ModuleType) -> pytypes.ModuleType:
    mod = pytypes.ModuleType("telethon.utils")

    def resolve_id(marked_id: int) -> tuple[int, type]:
        if marked_id >= 0:
            return marked_id, types_mod.PeerUser
        marked_id = -marked_id
        if marked_id > 1000000000000:
            return marked_id - 1000000000000, types_mod.PeerChannel
        return marked_id, types_mod.PeerChat

    def get_peer(peer: Any) -> Any:
        if isinstance(peer, (types_mod.PeerUser, types_mod.PeerChat, types_mod.PeerChannel)):
            return peer
        if isinstance(peer, types_mod.InputPeerUser):
            return types_mod.PeerUser(peer.user_id)
        if isinstance(peer, types_mod.InputPeerChat):
            return types_mod.PeerChat(peer.chat_id)
        if isinstance(peer, types_mod.InputPeerChannel):
            return types_mod.PeerChannel(peer.channel_id)
        if isinstance(peer, int):
            raw_id, peer_cls = resolve_id(peer)
            return peer_cls(raw_id)
        if isinstance(peer, types_mod.User):
            return types_mod.PeerUser(peer.id)
        if isinstance(peer, types_mod.Chat):
            return types_mod.PeerChat(peer.id)
        if isinstance(peer, types_mod.Channel):
            return types_mod.PeerChannel(peer.id)
        raise TypeError(f"Cannot cast {type(peer).__name__} to Peer")

    def get_peer_id(peer: Any, add_mark: bool = True) -> int:
        if isinstance(peer, int):
            return peer if add_mark else resolve_id(peer)[0]
        if isinstance(peer, types_mod.InputPeerSelf):
            raise TypeError("Cannot cast InputPeerSelf to int")
        p = get_peer(peer)
        if isinstance(p, types_mod.PeerUser):
            return int(p.user_id)
        if isinstance(p, types_mod.PeerChat):
            cid = int(p.chat_id)
            if not (0 < cid <= 9999999999):
                cid = resolve_id(cid)[0]
            return -cid if add_mark else cid
        cid = int(p.channel_id)
        if not (0 < cid <= 9999999999):
            cid = resolve_id(cid)[0]
        return -(1000000000000 + cid) if add_mark else cid

    def get_display_name(entity: Any) -> str:
        if entity is None:
            return ""
        first = getattr(entity, "first_name", None)
        last = getattr(entity, "last_name", None)
        if first and last:
            return f"{first} {last}"
        if first:
            return str(first)
        if last:
            return str(last)
        title = getattr(entity, "title", None)
        return str(title) if title else ""

    def encode_waveform(waveform: bytes | bytearray) -> bytes:
        bits_count = len(waveform) * 5
        bytes_count = (bits_count + 7) // 8
        result = bytearray(bytes_count + 1)
        for i, sample in enumerate(waveform):
            byte_index, bit_shift = divmod(i * 5, 8)
            value = (sample & 0b00011111) << bit_shift
            cur = struct.unpack("<H", result[byte_index : byte_index + 2])[0]
            result[byte_index : byte_index + 2] = struct.pack("<H", cur | value)
        return bytes(result[:bytes_count])

    def _get_extension(file: Any) -> str:
        if isinstance(file, (str, os.PathLike)):
            return os.path.splitext(os.fspath(file))[-1]
        name = getattr(file, "name", None)
        if isinstance(name, str):
            return os.path.splitext(name)[-1]
        return ""

    def is_image(file: Any) -> bool:
        return bool(re.match(r"\.(png|jpe?g)$", _get_extension(file), re.IGNORECASE))

    def get_input_photo(photo: Any) -> Any:
        if getattr(photo, "SUBCLASS_OF_ID", 0) == 0x846363E0:
            return photo
        if isinstance(photo, types_mod.MessageMediaPhoto):
            photo = photo.photo
        if isinstance(photo, types_mod.Photo):
            return types_mod.InputPhoto(
                id=photo.id,
                access_hash=photo.access_hash,
                file_reference=photo.file_reference,
            )
        if isinstance(photo, types_mod.PhotoEmpty):
            return types_mod.InputPhotoEmpty()
        raise TypeError(f"Cannot cast {type(photo).__name__} to InputPhoto")

    mod.resolve_id = resolve_id  # type: ignore[attr-defined]
    mod.get_peer = get_peer  # type: ignore[attr-defined]
    mod.get_peer_id = get_peer_id  # type: ignore[attr-defined]
    mod.get_display_name = get_display_name  # type: ignore[attr-defined]
    mod.encode_waveform = encode_waveform  # type: ignore[attr-defined]
    mod.is_image = is_image  # type: ignore[attr-defined]
    mod.get_input_photo = get_input_photo  # type: ignore[attr-defined]
    return mod


def _build_events_module() -> pytypes.ModuleType:
    mod = pytypes.ModuleType("telethon.events")

    class StopPropagation(Exception):
        pass

    class _EventFilter:
        __slots__ = ("chats", "blacklist_chats", "func")

        class Event:
            pass

        def __init__(self, chats: Any = None, *, blacklist_chats: bool = False, func: Any = None) -> None:
            self.chats = chats
            self.blacklist_chats = blacklist_chats
            self.func = func

    class NewMessage(_EventFilter):
        __slots__ = ("incoming", "outgoing", "from_users", "forwards", "pattern")

        class Event:
            pass

        def __init__(
            self,
            chats: Any = None,
            *,
            blacklist_chats: bool = False,
            func: Any = None,
            incoming: bool | None = None,
            outgoing: bool | None = None,
            from_users: Any = None,
            forwards: bool | None = None,
            pattern: Any = None,
        ) -> None:
            super().__init__(chats, blacklist_chats=blacklist_chats, func=func)
            self.incoming = incoming
            self.outgoing = outgoing
            self.from_users = from_users
            self.forwards = forwards
            self.pattern = pattern

    class CallbackQuery(_EventFilter):
        __slots__ = ("data", "pattern")

        class Event:
            pass

        def __init__(
            self,
            chats: Any = None,
            *,
            blacklist_chats: bool = False,
            func: Any = None,
            data: Any = None,
            pattern: Any = None,
        ) -> None:
            super().__init__(chats, blacklist_chats=blacklist_chats, func=func)
            self.data = data
            self.pattern = pattern

    class InlineQuery(_EventFilter):
        __slots__ = ("pattern",)

        class Event:
            pass

        def __init__(
            self,
            chats: Any = None,
            *,
            blacklist_chats: bool = False,
            func: Any = None,
            pattern: Any = None,
        ) -> None:
            super().__init__(chats, blacklist_chats=blacklist_chats, func=func)
            self.pattern = pattern

    class MessageDeleted(_EventFilter):
        __slots__ = ()

        class Event:
            pass

    class Raw:
        __slots__ = ("types", "func")

        def __init__(self, types: Any = None, *, func: Any = None) -> None:
            self.types = types
            self.func = func

    mod.StopPropagation = StopPropagation  # type: ignore[attr-defined]
    mod.NewMessage = NewMessage  # type: ignore[attr-defined]
    mod.CallbackQuery = CallbackQuery  # type: ignore[attr-defined]
    mod.InlineQuery = InlineQuery  # type: ignore[attr-defined]
    mod.MessageDeleted = MessageDeleted  # type: ignore[attr-defined]
    mod.Raw = Raw  # type: ignore[attr-defined]
    return mod


def _build_button_class(types_mod: pytypes.ModuleType) -> type:
    class Button:
        __slots__ = ("button", "resize", "single_use", "selective", "persistent", "placeholder")

        def __init__(
            self,
            button: Any,
            *,
            resize: bool | None = None,
            single_use: bool | None = None,
            selective: bool | None = None,
            persistent: bool | None = None,
            placeholder: str | None = None,
        ) -> None:
            self.button = button
            self.resize = resize
            self.single_use = single_use
            self.selective = selective
            self.persistent = persistent
            self.placeholder = placeholder

        @staticmethod
        def _get_style(style: str | None = None, icon: int | None = None) -> Any:
            if style is not None:
                if not isinstance(style, str) or (style := style.lower()) not in {"primary", "danger", "success"}:
                    raise ValueError(
                        "Invalid value. Must be either one of 'primary', 'danger' and 'success', or None"
                    )
                return types_mod.KeyboardButtonStyle(**{f"bg_{style}": True, "icon": icon})
            return types_mod.KeyboardButtonStyle(icon=icon)

        @staticmethod
        def _is_inline(button: Any) -> bool:
            return isinstance(button, types_mod.KeyboardInlineButton)

        @staticmethod
        def inline(text: str, data: Any = None, style: str | None = None, icon: int | None = None) -> Any:
            if not data:
                data = text.encode("utf-8")
            elif not isinstance(data, (bytes, bytearray, memoryview)):
                data = str(data).encode("utf-8")
            if len(data) > 64:
                raise ValueError("Too many bytes for the data")
            return types_mod.KeyboardInlineButton(
                text,
                types_mod.InlineButtonTypeCallback(bytes(data)),
                style=Button._get_style(style, icon),
            )

        @staticmethod
        def switch_inline(
            text: str,
            query: str = "",
            same_peer: bool = False,
            style: str | None = None,
            icon: int | None = None,
        ) -> Any:
            return types_mod.KeyboardInlineButton(
                text,
                types_mod.InlineButtonTypeSwitchInline(query, same_peer),
                style=Button._get_style(style, icon),
            )

        @staticmethod
        def url(text: str, url: str | None = None, style: str | None = None, icon: int | None = None) -> Any:
            return types_mod.KeyboardInlineButton(
                text,
                types_mod.InlineButtonTypeUrl(url or text),
                style=Button._get_style(style, icon),
            )

        @classmethod
        def text(
            cls,
            text: str,
            *,
            resize: bool | None = None,
            single_use: bool | None = None,
            selective: bool | None = None,
            persistent: bool | None = None,
            placeholder: str | None = None,
            style: str | None = None,
            icon: int | None = None,
        ) -> Button:
            return cls(
                types_mod.KeyboardButton(text, types_mod.ButtonTypeDefault(), style=cls._get_style(style, icon)),
                resize=resize,
                single_use=single_use,
                selective=selective,
                persistent=persistent,
                placeholder=placeholder,
            )

        @classmethod
        def request_phone(
            cls,
            text: str,
            style: str | None = None,
            icon: int | None = None,
            *,
            resize: bool | None = None,
            single_use: bool | None = None,
            selective: bool | None = None,
            persistent: bool | None = None,
            placeholder: str | None = None,
        ) -> Button:
            return cls(
                types_mod.KeyboardButton(
                    text, types_mod.ButtonTypeRequestPhone(), style=cls._get_style(style, icon)
                ),
                resize=resize,
                single_use=single_use,
                selective=selective,
                persistent=persistent,
                placeholder=placeholder,
            )

        @classmethod
        def request_location(
            cls,
            text: str,
            style: str | None = None,
            icon: int | None = None,
            *,
            resize: bool | None = None,
            single_use: bool | None = None,
            selective: bool | None = None,
            persistent: bool | None = None,
            placeholder: str | None = None,
        ) -> Button:
            return cls(
                types_mod.KeyboardButton(
                    text, types_mod.ButtonTypeRequestGeoLocation(), style=cls._get_style(style, icon)
                ),
                resize=resize,
                single_use=single_use,
                selective=selective,
                persistent=persistent,
                placeholder=placeholder,
            )

        @classmethod
        def request_poll(
            cls,
            text: str,
            style: str | None = None,
            icon: int | None = None,
            *,
            force_quiz: bool = False,
            resize: bool | None = None,
            single_use: bool | None = None,
            selective: bool | None = None,
            persistent: bool | None = None,
            placeholder: str | None = None,
        ) -> Button:
            return cls(
                types_mod.KeyboardButton(
                    text, types_mod.ButtonTypeRequestPoll(force_quiz), style=cls._get_style(style, icon)
                ),
                resize=resize,
                single_use=single_use,
                selective=selective,
                persistent=persistent,
                placeholder=placeholder,
            )

        @staticmethod
        def clear(selective: bool | None = None) -> Any:
            return types_mod.ReplyKeyboardHide(selective=selective)

        @staticmethod
        def force_reply(
            single_use: bool | None = None,
            selective: bool | None = None,
            placeholder: str | None = None,
        ) -> Any:
            return types_mod.ReplyKeyboardForceReply(
                single_use=single_use,
                selective=selective,
                placeholder=placeholder,
            )

    return Button


def install_botonly_telethon_stub() -> bool:
    """Install lightweight pure-stdlib `telethon` stubs into `sys.modules` for Bot-only mode.

    Returns `True` if installed, or `False` if `telethon` is already present in `sys.modules`.
    """
    if "telethon" in sys.modules:
        return False

    root = pytypes.ModuleType("telethon")
    root.__path__ = []  # mark as package
    root.__bridge_botonly_stub__ = True  # type: ignore[attr-defined]

    tl_mod = pytypes.ModuleType("telethon.tl")
    tl_mod.__path__ = []
    tl_mod.TLObject = _TLObject  # type: ignore[attr-defined]
    tl_mod.TLRequest = _TLRequest  # type: ignore[attr-defined]

    types_mod, types_upload_mod = _build_types_module()
    fn_mods = _build_functions_modules()
    fn_mod = fn_mods["telethon.tl.functions"]
    errors_mod = _build_errors_module()
    events_mod = _build_events_module()
    helpers_mod = _build_helpers_module()
    utils_mod = _build_utils_module(types_mod)

    ext_mod = pytypes.ModuleType("telethon.extensions")
    ext_mod.__path__ = []
    html_mod = _build_html_module(types_mod, helpers_mod)
    ext_mod.html = html_mod  # type: ignore[attr-defined]

    net_mod = pytypes.ModuleType("telethon.network")
    net_mod.__path__ = []
    sender_mod = pytypes.ModuleType("telethon.network.mtprotosender")

    class MTProtoSender:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("MTProtoSender is unavailable in Bot-only mode")

    sender_mod.MTProtoSender = MTProtoSender  # type: ignore[attr-defined]
    net_mod.mtprotosender = sender_mod  # type: ignore[attr-defined]

    class TelegramClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("TelegramClient is unavailable in Bot-only mode; configure TG_API_ID and TG_API_HASH")

    button_cls = _build_button_class(types_mod)

    tl_mod.types = types_mod  # type: ignore[attr-defined]
    tl_mod.functions = fn_mod  # type: ignore[attr-defined]

    alltl_mod = pytypes.ModuleType("telethon.tl.alltlobjects")
    alltl_mod.LAYER = LAYER  # type: ignore[attr-defined]
    alltl_mod.tlobjects = {}  # type: ignore[attr-defined]

    class _LazyAllTLFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
            if fullname == "telethon.tl.alltlobjects":
                return importlib.machinery.ModuleSpec(fullname, self)
            return None

        def create_module(self, spec: Any) -> Any:
            tl_mod.alltlobjects = alltl_mod  # type: ignore[attr-defined]
            return alltl_mod

        def exec_module(self, module: Any) -> None:
            pass

    if not any(type(f).__name__ == "_LazyAllTLFinder" for f in sys.meta_path):
        sys.meta_path.insert(0, _LazyAllTLFinder())

    root.Button = button_cls  # type: ignore[attr-defined]
    root.TelegramClient = TelegramClient  # type: ignore[attr-defined]
    root.errors = errors_mod  # type: ignore[attr-defined]
    root.events = events_mod  # type: ignore[attr-defined]
    root.functions = fn_mod  # type: ignore[attr-defined]
    root.helpers = helpers_mod  # type: ignore[attr-defined]
    root.types = types_mod  # type: ignore[attr-defined]
    root.utils = utils_mod  # type: ignore[attr-defined]
    root.tl = tl_mod  # type: ignore[attr-defined]
    root.extensions = ext_mod  # type: ignore[attr-defined]
    root.network = net_mod  # type: ignore[attr-defined]

    modules: dict[str, pytypes.ModuleType] = {
        "telethon": root,
        "telethon.tl": tl_mod,
        "telethon.tl.types": types_mod,
        "telethon.tl.types.upload": types_upload_mod,
        "telethon.errors": errors_mod,
        "telethon.events": events_mod,
        "telethon.utils": utils_mod,
        "telethon.helpers": helpers_mod,
        "telethon.extensions": ext_mod,
        "telethon.extensions.html": html_mod,
        "telethon.network": net_mod,
        "telethon.network.mtprotosender": sender_mod,
    }
    modules.update(fn_mods)
    sys.modules.update(modules)
    return True
