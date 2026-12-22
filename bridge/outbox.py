"""Durable Telegram delivery retry classification, backoff, and outbox orchestration (Issue #6)."""
from __future__ import annotations

import asyncio
import random

import httpx
from telethon import errors

from .botapi import BotApiFileTooBigError
from .wechat import WeChatError

TG_WRITING_EVENT_KINDS = frozenset({
    "message.committed",
    "message.updated",
    "message.recalled",
    "friend_request.updated",
    "moment_notice.committed",
    "moment_notice.removed",
    "contact.updated",
    "group.updated",
    "account.connection",
})

_HTTPX_TRANSIENT_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
)

_TELETHON_TRANSIENT_ERRORS: tuple[type[BaseException], ...] = tuple(
    cls for cls in (
        getattr(errors, "FloodWaitError", None),
        getattr(errors, "ServerError", None),
        getattr(errors, "TimedOutError", None),
        getattr(errors, "RpcCallFailError", None),
        getattr(errors, "RpcMcgetFailError", None),
        getattr(errors, "InterdcCallErrorError", None),
        getattr(errors, "InterdcCallRichErrorError", None),
    )
    if isinstance(cls, type)
)

_NON_TRANSIENT_TG_ERRORS: tuple[type[BaseException], ...] = tuple(
    cls for cls in (
        asyncio.CancelledError,
        WeChatError,
        BotApiFileTooBigError,
        getattr(errors, "BadRequestError", None),
        getattr(errors, "ChatWriteForbiddenError", None),
        getattr(errors, "ChatAdminRequiredError", None),
        getattr(errors, "ChatIdInvalidError", None),
        getattr(errors, "TopicDeletedError", None),
        getattr(errors, "MessageNotModifiedError", None),
        getattr(errors, "ChatNotModifiedError", None),
    )
    if isinstance(cls, type)
)


def is_tg_writing_event(kind: str | None) -> bool:
    """True for SSE event kinds that may perform Telegram write RPCs."""
    return str(kind or "") in TG_WRITING_EVENT_KINDS


def is_transient_tg_error(exc: BaseException) -> bool:
    """True when `exc` represents a transient Telegram transport, timeout, rate-limit, or 5xx error.

    Explicitly excludes `WeChatError`, `httpx` exceptions tagged `_tg_origin = False` (from `WeChatClient`),
    permanent Telegram 4xx RPC errors, local filesystem `OSError`s, and `CancelledError`.
    """
    if isinstance(exc, _NON_TRANSIENT_TG_ERRORS):
        return False
    if getattr(exc, "_tg_origin", None) is False:
        return False
    if isinstance(exc, _HTTPX_TRANSIENT_ERRORS):
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    if _TELETHON_TRANSIENT_ERRORS and isinstance(exc, _TELETHON_TRANSIENT_ERRORS):
        return True
    if isinstance(exc, errors.RPCError):
        code = getattr(exc, "code", None)
        if isinstance(code, int) and (code == 429 or code >= 500):
            return True
    return False


def flood_wait_seconds(exc: BaseException) -> float | None:
    """Return the wait duration in seconds if `exc` is a Telegram FloodWaitError, else None."""
    if isinstance(exc, errors.FloodWaitError):
        secs = getattr(exc, "seconds", 1)
        try:
            val = float(secs)
        except (TypeError, ValueError):
            val = 1.0
        return max(1.0, val)
    return None


def compute_probe_backoff(streak: int, *, base: float = 2.0, cap: float = 30.0) -> float:
    """Exponential global Telegram reachability probe backoff (2s -> 4s -> 8s -> 16s -> 30s + jitter)."""
    step = max(1, int(streak))
    delay = min(float(cap), float(base) * (2 ** min(step - 1, 10)))
    return delay + random.uniform(0.0, min(0.5, delay * 0.25))


def compute_row_backoff(attempts: int, *, base: float = 2.0, cap: float = 300.0) -> float:
    """Per-row exponential backoff for item-specific transient failures when Telegram itself is reachable."""
    step = max(0, int(attempts))
    delay = min(float(cap), float(base) * (2 ** min(step, 8)))
    return delay + random.uniform(0.0, min(1.0, delay * 0.1))


def outbox_dedupe_spec(event: dict) -> tuple[str, bool]:
    """Return `(dedupe_key, replace_on_dedupe)` for an SSE event payload."""
    kind = str(event.get("kind") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}

    if kind == "message.committed":
        mid = str(data.get("messageId") or "").strip()
        return (f"msg:{mid}" if mid else "", False)

    if kind == "message.updated":
        mid = str(data.get("messageId") or "").strip()
        if not mid:
            return ("", False)
        if data.get("change") == "file_upload_completed":
            return (f"msg_file:{mid}", False)
        return (f"msg_upd:{mid}", True)

    if kind == "message.recalled":
        tid = str(data.get("threadId") or "").strip()
        ident = str(data.get("messageId") or data.get("serverId") or "").strip()
        return (f"recall:{tid}:{ident}" if ident else "", False)

    if kind == "friend_request.updated":
        rid = str(data.get("requestId") or "").strip()
        return (f"fr:{rid}" if rid else "", True)

    if kind == "moment_notice.committed":
        nid = str(data.get("id") or "").strip()
        return (f"mn_add:{nid}" if nid else "", False)

    if kind == "moment_notice.removed":
        nid = str(data.get("id") or "").strip()
        if nid:
            return (f"mn_rem:{nid}", False)
        mid = str(data.get("momentId") or "").strip()
        cid = str(data.get("commentId") or "").strip()
        if mid or cid:
            return (f"mn_rem:{mid}:{cid}", False)
        return ("", False)

    if kind == "contact.updated":
        cid = str(data.get("contactId") or "").strip()
        return (f"contact:{cid}" if cid else "", True)

    if kind == "group.updated":
        gid = str(data.get("groupId") or "").strip()
        return (f"group:{gid}" if gid else "", True)

    if kind == "account.connection":
        state = str(data.get("state") or "").strip().lower()
        if state == "auth_required":
            return ("conn:auth_required", True)
        return (f"conn:{state}" if state else "", True)

    return ("", False)
