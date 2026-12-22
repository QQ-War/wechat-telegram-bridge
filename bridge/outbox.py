"""Durable Telegram delivery retry classification, backoff, and outbox orchestration (Issue #6)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time

import httpx
from telethon import TelegramClient, errors

from .botapi import BotApiFileTooBigError
from .wechat import WeChatError

log = logging.getLogger("bridge.outbox")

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


def is_event_queueable(event: dict) -> bool:
    """True when an event may perform Telegram writes and should participate in outbox ordering/retry."""
    kind = str(event.get("kind") or "")
    if not is_tg_writing_event(kind):
        return False
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if kind == "message.committed":
        origin = data.get("origin")
        if origin not in ("live", "catchup") and data.get("direction") != "outgoing":
            return False
    elif kind == "account.connection":
        state = str(data.get("state") or "").strip().lower()
        if state != "auth_required":
            return False
    return True


def _format_drop_summary(stats: dict) -> str:
    expired = max(0, int(stats.get("expired") or 0))
    overflow = max(0, int(stats.get("overflow") or 0))
    total = expired + overflow
    parts: list[str] = []
    if expired:
        parts.append(f"超期 {expired} 条")
    if overflow:
        parts.append(f"队列溢出 {overflow} 条")
    detail = f"（{'，'.join(parts)}）" if parts else ""
    return (
        f"⚠️ Telegram 不可达期间有 {total} 条微信事件未能保留并已丢弃{detail}，"
        "当前连接已恢复，其余积压事件已继续同步。"
    )


class OutboxMixin:
    """Durable SQLite outbox, per-session serialization, reachability probe, and replay loop for Bridge."""

    def _init_outbox(self) -> None:
        b = self.cfg.bridge
        self._outbox_max_items: int = int(b.tg_retry_max_items)
        self._outbox_max_age_seconds: float = float(b.tg_retry_max_age_hours) * 3600.0
        self._outbox_enabled: bool = self._outbox_max_items > 0
        self._dirty_outbox_sessions: set[str] = (
            self.store.outbox_sessions() if self._outbox_enabled else set()
        )
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_lock_refs: dict[str, int] = {}
        self._tg_outage_streak: int = 0
        self._tg_next_probe_at: float = 0.0
        self._outbox_wakeup: asyncio.Event | None = None
        self._outbox_probe_base: float = 2.0
        self._outbox_probe_cap: float = 30.0
        self._outbox_row_base: float = 2.0
        self._outbox_row_cap: float = 300.0
        self._outbox_probe_timeout: float = 10.0

    def _get_outbox_wakeup(self) -> asyncio.Event:
        if self._outbox_wakeup is None:
            self._outbox_wakeup = asyncio.Event()
        return self._outbox_wakeup

    def _wake_outbox(self) -> None:
        if self._outbox_wakeup is not None:
            self._outbox_wakeup.set()

    @contextlib.asynccontextmanager
    async def _session_lock(self, session_key: str):
        key = str(session_key or "default")
        lock = self._session_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[key] = lock
        self._session_lock_refs[key] = self._session_lock_refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            rem = self._session_lock_refs.get(key, 1) - 1
            if rem <= 0:
                self._session_lock_refs.pop(key, None)
                if self._session_locks.get(key) is lock and not lock.locked():
                    self._session_locks.pop(key, None)
            else:
                self._session_lock_refs[key] = rem

    def _note_tg_outage(self, exc: BaseException, *, now: float | None = None) -> float:
        t = time.time() if now is None else float(now)
        self._tg_outage_streak += 1
        delay = compute_probe_backoff(
            self._tg_outage_streak,
            base=self._outbox_probe_base,
            cap=self._outbox_probe_cap,
        )
        self._tg_next_probe_at = t + delay
        if self._tg_outage_streak == 1 or self._tg_outage_streak % 5 == 0:
            log.warning(
                "Telegram appears unreachable (%s: %s); queuing outgoing events and probing again in %.1fs (streak=%d)",
                type(exc).__name__, exc, delay, self._tg_outage_streak,
            )
        return self._tg_next_probe_at

    def _enqueue_outbox_event(
        self,
        event: dict,
        *,
        session_key: str | None = None,
        exc: BaseException | None = None,
        next_retry_at: float | None = None,
        now: float | None = None,
    ) -> int | None:
        if not self._outbox_enabled:
            return None
        from .core import _event_session_key

        t = time.time() if now is None else float(now)
        skey = str(session_key or _event_session_key(event))
        kind = str(event.get("kind") or "")
        dk, replace = outbox_dedupe_spec(event)
        err_text = f"{type(exc).__name__}: {exc}" if exc is not None else ""
        if next_retry_at is not None:
            retry_at = float(next_retry_at)
        elif exc is not None and (fw := flood_wait_seconds(exc)) is not None:
            retry_at = t + fw + 1.0
            log.warning(
                "Telegram FloodWait %.0fs on %s (session=%s); queued for retry",
                fw, kind, skey,
            )
        elif exc is not None:
            retry_at = self._note_tg_outage(exc, now=t)
        elif self._tg_outage_streak > 0:
            retry_at = self._tg_next_probe_at
        else:
            retry_at = t

        row_id, dropped = self.store.enqueue_outbox(
            skey,
            kind,
            event,
            dedupe_key=dk,
            replace_on_dedupe=replace,
            created_at=t,
            next_retry_at=retry_at,
            last_error=err_text,
            max_items=self._outbox_max_items,
        )
        self._dirty_outbox_sessions.add(skey)
        if dropped > 0:
            self._dirty_outbox_sessions = self.store.outbox_sessions()
            log.warning("Telegram outbox reached max_items=%d; evicted %d oldest event(s)",
                        self._outbox_max_items, dropped)
        self._wake_outbox()
        return row_id

    async def _probe_telegram_reachable(self) -> bool:
        bot = getattr(self, "bot", None)
        if bot is None:
            return False
        if isinstance(bot, TelegramClient) and not bot.is_connected():
            return False
        user = getattr(self, "user", None)
        if not getattr(self, "bot_only", True) and isinstance(user, TelegramClient) and not user.is_connected():
            return False
        get_me = getattr(bot, "get_me", None)
        if not callable(get_me):
            return True
        try:
            await asyncio.wait_for(get_me(), timeout=self._outbox_probe_timeout)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("Telegram reachability probe failed (%s: %s)", type(e).__name__, e)
            return False

    async def _maybe_send_outbox_drop_summary(self, stats: dict) -> None:
        if not getattr(self, "owner_id", None):
            return
        text = _format_drop_summary(stats)
        try:
            sent = await self.notify(text, parse_mode="html", link_preview=False, raise_transient=True)
        except Exception as e:
            if is_transient_tg_error(e):
                if (fw := flood_wait_seconds(e)) is None:
                    self._note_tg_outage(e)
                return
            log.warning("Could not deliver outbox drop summary (%s); clearing stats", e)
            self.store.clear_outbox_drop_stats()
            return
        if sent is not None:
            self.store.clear_outbox_drop_stats()

    async def _outbox_step(self, *, now: float | None = None) -> float | None:
        """Run one prune / probe / drain cycle. Returns seconds until next wakeup, or None to wait for signal."""
        if not self._outbox_enabled:
            return None
        t = time.time() if now is None else float(now)

        exp, ovf = self.store.prune_outbox(
            t, max_age_seconds=self._outbox_max_age_seconds, max_items=self._outbox_max_items,
        )
        if exp or ovf:
            self._dirty_outbox_sessions = self.store.outbox_sessions()
            log.warning("Pruned Telegram outbox: %d expired, %d overflow", exp, ovf)

        has_rows = bool(self._dirty_outbox_sessions) or self.store.outbox_count() > 0
        drop_stats = self.store.get_outbox_drop_stats()
        if not has_rows and not drop_stats:
            if self._tg_outage_streak > 0:
                if t < self._tg_next_probe_at:
                    return max(0.05, self._tg_next_probe_at - t)
                if await self._probe_telegram_reachable():
                    log.info("Telegram connection restored")
                    self._tg_outage_streak = 0
                    self._tg_next_probe_at = 0.0
                    return None
                self._note_tg_outage(ConnectionError("Telegram reachability probe failed"), now=t)
                return max(0.05, self._tg_next_probe_at - t)
            return None

        if self._tg_outage_streak > 0:
            if t < self._tg_next_probe_at:
                return max(0.05, self._tg_next_probe_at - t)
            if not await self._probe_telegram_reachable():
                self._note_tg_outage(ConnectionError("Telegram reachability probe failed"), now=t)
                return max(0.05, self._tg_next_probe_at - t)
            log.info("Telegram connection restored; resuming queued WeChat event delivery")
            self._tg_outage_streak = 0
            self._tg_next_probe_at = 0.0

        heads = self.store.outbox_due_heads(t, limit=32)
        for row in heads:
            skey = row["session_key"]
            row_id = row["id"]
            async with self._session_lock(skey):
                try:
                    await self._dispatch_event(row["payload"], is_replay=True)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if not is_transient_tg_error(e):
                        log.exception(
                            "Dropping non-transient failed outbox %s event (id=%s, session=%s)",
                            row["kind"], row_id, skey,
                        )
                        self.store.outbox_complete(row_id)
                        if not self.store.outbox_has_session(skey):
                            self._dirty_outbox_sessions.discard(skey)
                        continue
                    fw = flood_wait_seconds(e)
                    if fw is not None:
                        retry_at = t + fw + 1.0
                        self.store.outbox_reschedule(
                            row_id, next_retry_at=retry_at, last_error=f"FloodWaitError({fw:.0f}s)",
                        )
                        log.warning(
                            "Outbox %s (id=%s, session=%s) hit Telegram FloodWait %.0fs; deferring session",
                            row["kind"], row_id, skey, fw,
                        )
                        continue
                    still_ok = await self._probe_telegram_reachable()
                    if not still_ok:
                        retry_at = self._note_tg_outage(e, now=t)
                        self.store.outbox_reschedule(
                            row_id, next_retry_at=retry_at, last_error=f"{type(e).__name__}: {e}",
                        )
                        break
                    row_delay = compute_row_backoff(
                        row["attempts"], base=self._outbox_row_base, cap=self._outbox_row_cap,
                    )
                    self.store.outbox_reschedule(
                        row_id, next_retry_at=t + row_delay, last_error=f"{type(e).__name__}: {e}",
                    )
                    log.warning(
                        "Outbox %s (id=%s, session=%s) failed with %s while Telegram is reachable; "
                        "retrying row in %.1fs",
                        row["kind"], row_id, skey, type(e).__name__, row_delay,
                    )
                    continue

                self.store.outbox_complete(row_id)
                if not self.store.outbox_has_session(skey):
                    self._dirty_outbox_sessions.discard(skey)

        if self._tg_outage_streak == 0:
            stats = self.store.get_outbox_drop_stats()
            if stats:
                await self._maybe_send_outbox_drop_summary(stats)

        if self._tg_outage_streak > 0:
            return max(0.05, self._tg_next_probe_at - t)
        if self.store.outbox_due_heads(t, limit=1):
            return 0.0
        next_at = self.store.outbox_next_retry_at()
        if next_at is not None:
            return max(0.05, next_at - t)
        return None

    async def outbox_loop(self) -> None:
        """Background worker that probes Telegram recovery and replays persisted outbox events."""
        if not self._outbox_enabled:
            return
        ev = self._get_outbox_wakeup()
        if self._dirty_outbox_sessions or self.store.get_outbox_drop_stats():
            ev.set()
        while True:
            try:
                ev.clear()
                wait_s = await self._outbox_step()
                if wait_s is not None and wait_s <= 0.0:
                    await asyncio.sleep(0)
                    continue
                if wait_s is None:
                    await ev.wait()
                else:
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=wait_s)
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Unexpected error in Telegram outbox worker; retrying in 5s")
                await asyncio.sleep(5.0)

