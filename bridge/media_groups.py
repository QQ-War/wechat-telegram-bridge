"""Bidirectional WeChat media groups (`mediaGroup`) and batch sends (`media_batch`).

Telegram -> WeChat:
- Debounces photo/video items sharing a Telegram `grouped_id` (`media_group_id` in Bot API) into one
  `POST /sends` (`kind="media_batch"`) request (2 items with `asSet=False`, 3..99 items with `asSet=True`),
  carrying `quote` directly on the batch when replying (agent-wechat >= 4.9.0).
- Sends any album caption afterwards as a separate text message (carrying `quote` only when the album
  consisted of unquotable items such as plain files).
- Maps every Telegram message ID individually to its returned WeChat `messageId`/`serverMessageId`
  so echo suppression, quoting, and single-item recall keep working.
- On `partial` / failed batches with retryable items, posts a summary card with an inline
  `[🔄 重试失败项 (N)]` button that invokes `POST /media-jobs/{id}/retry` in the original media group.

WeChat -> Telegram:
- Buffers incoming/outgoing WeChat `IMAGE`/`VIDEO` messages carrying `mediaGroup` (`id`, `count`, `type`),
  flushing immediately once `count` items arrive, on idle/max timeout, or before any non-group message
  or recall in the same thread.
- Sorts members by numeric `serverId`, splits groups > 10 items into sequential <= 10-item Telegram
  `sendMediaGroup` albums (mixed photo + video), maps every Telegram message individually to its WeChat
  message, reports per-item download failures, and falls back to individual sends if Telegram refuses an album.
"""
from __future__ import annotations

import asyncio
import io
import logging
import secrets
import time
from collections import OrderedDict
from typing import Any

from telethon import Button, TelegramClient, errors, types

from . import stickers, tgtransfer
from .botapi import AlbumMediaItem, BotApiFileTooBigError
from .formatting import MEDIA_REASONS, TG_CAPTION_LIMIT, _chunks, _esc
from .mem import maybe_trim_memory
from .outbox import SessionDeferredError, is_transient_tg_error
from .wechat import (
    IMAGE,
    MEDIA_BATCH_MAX_ITEMS,
    MEDIA_BATCH_MIN_ITEMS,
    MEDIA_BATCH_SET_MIN_ITEMS,
    PARTIAL_QUOTE_ERROR_CODES,
    QUOTE_ERROR_CODES,
    QUOTED_MEDIA_SEND_KINDS,
    SEND_OK,
    VIDEO,
    Media,
    WeChatError,
)

log = logging.getLogger("media_groups")

TG_ALBUM_DEBOUNCE_SECONDS = 0.6
TG_ALBUM_MAX_WAIT_SECONDS = 2.5
WX_MEDIA_GROUP_IDLE_SECONDS = 1.5
WX_MEDIA_GROUP_MAX_WAIT_SECONDS = 6.0
TG_MEDIA_GROUP_MAX_ITEMS = 10
TRIM_MEDIA_BYTES = 1 * 1024 * 1024
_RETRY_CACHE_MAX_ENTRIES = 256


def _numeric_server_id_key(msg: dict) -> tuple[int, int, str]:
    raw = str(msg.get("serverId") or "").strip()
    if raw.isdigit():
        return (0, int(raw), raw)
    return (1, 0, raw)


def _format_reason_zh(raw_reason: str | None) -> str:
    code = str(raw_reason or "failed").strip() or "failed"
    zh = MEDIA_REASONS.get(code, code)
    return f"{zh}（{code}）" if zh != code else code


def _summarize_batch_outcomes(
    outcomes: list[dict],
    total_count: int,
    *,
    job_state: str = "",
    retry_token: str | None = None,
) -> tuple[str, list | None, bool, int]:
    """Build the Chinese status summary for a `media_batch` job.

    Returns `(html_text, buttons, all_accepted, retryable_count)`.
    """
    accepted = 0
    retryable_items: list[tuple[int, str]] = []
    non_retryable_failed: list[tuple[int, str]] = []
    needs_review_indices: list[int] = []

    for out in outcomes:
        if not isinstance(out, dict):
            continue
        idx = int(out.get("index", 0))
        st = str(out.get("state") or "")
        reason = out.get("reason")
        if st == "accepted":
            accepted += 1
        elif st == "needs_review":
            needs_review_indices.append(idx + 1)
        elif out.get("retryable") and st in ("failed", "cancelled"):
            retryable_items.append((idx + 1, _format_reason_zh(reason)))
        elif st in ("failed", "cancelled"):
            non_retryable_failed.append((idx + 1, _format_reason_zh(reason)))

    total = max(total_count, len(outcomes))
    retryable_count = len(retryable_items)
    failed_count = retryable_count + len(non_retryable_failed)
    all_accepted = (
        accepted >= total
        and failed_count == 0
        and not needs_review_indices
        and job_state in ("accepted", "completed", "succeeded")
    )
    if all_accepted:
        return f"✅ 批量媒体已全部发送成功（共 {total} 项）", None, True, 0

    parts = [f"成功 {accepted} 项"]
    if failed_count:
        parts.append(f"失败 {failed_count} 项")
    if needs_review_indices:
        parts.append(f"状态未知 {len(needs_review_indices)} 项")
    lines = [f"⚠️ 批量媒体发送未全部完成：{'，'.join(parts)}。"]

    detail_items = retryable_items + non_retryable_failed
    if detail_items:
        shown = detail_items[:5]
        desc = "；".join(f"第 {i} 项：{_esc(r)}" for i, r in shown)
        if len(detail_items) > len(shown):
            desc += f" 等 {len(detail_items)} 项"
        lines.append(f"失败原因：{desc}")

    if needs_review_indices:
        idx_str = "、".join(str(i) for i in needs_review_indices[:5])
        if len(needs_review_indices) > 5:
            idx_str += f" 等 {len(needs_review_indices)} 项"
        lines.append(f"第 {idx_str} 项结果未知，请在手机微信上核对，重试时不会重复发送这些项。")

    buttons = None
    if retryable_count > 0 and retry_token:
        buttons = [[Button.inline(f"🔄 重试失败项 ({retryable_count})", f"mbretry:{retry_token}".encode("utf-8"))]]
    return "\n".join(lines), buttons, False, retryable_count


class MediaGroupsMixin:
    """Mixin on `Bridge` handling bidirectional Telegram albums <-> WeChat media groups."""

    def _init_media_groups(self) -> None:
        # Telegram -> WeChat album batching
        self._tg_album_debounce: float = TG_ALBUM_DEBOUNCE_SECONDS
        self._tg_album_max_wait: float = TG_ALBUM_MAX_WAIT_SECONDS
        self._tg_album_batches: dict[tuple[int, str], dict] = {}
        self._tg_album_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._tg_album_inflight: dict[tuple[int, str], asyncio.Task] = {}
        self._media_batch_retries: OrderedDict[str, dict] = OrderedDict()
        self._media_batch_retry_busy: set[str] = set()
        # WeChat -> Telegram mediaGroup buffering
        self._wx_group_idle: float = WX_MEDIA_GROUP_IDLE_SECONDS
        self._wx_group_max_wait: float = WX_MEDIA_GROUP_MAX_WAIT_SECONDS
        self._wx_media_groups: dict[tuple[str, str], dict] = {}
        self._wx_group_locks: dict[str, asyncio.Lock] = {}
        self._wx_group_inflight: dict[str, set[asyncio.Task]] = {}
        self._wx_group_active_bufs: dict[int, dict] = {}
        self._buffered_wx_group_msgs: set[str] = set()

    # ======================================================================
    # Direction A: Telegram -> WeChat (`media_batch`)
    # ======================================================================
    def _is_tg_album_msg(self, msg) -> bool:
        gid = getattr(msg, "grouped_id", None)
        if gid is None or str(gid) == "":
            return False
        media = getattr(msg, "media", None)
        if not media or isinstance(media, (types.MessageMediaWebPage, types.MessageMediaDice, types.MessageMediaEmpty)):
            return False
        return True

    async def _maybe_buffer_tg_album(
        self, chat_id: int, thread_id: str, msg, *, tg_side: str,
    ) -> bool:
        """Buffer a Telegram grouped media message for `media_batch`. Returns True if intercepted."""
        if not self._is_tg_album_msg(msg):
            return False
        gid = str(msg.grouped_id)
        key = (chat_id, thread_id)
        existing = self._tg_album_batches.get(key)
        if existing is not None and existing["grouped_id"] != gid:
            await self._flush_pending_tg_albums(chat_id, thread_id)
            existing = None

        now = time.monotonic()
        if existing is None:
            batch = {
                "grouped_id": gid,
                "items": [],
                "started_at": now,
                "timer": None,
            }
            self._tg_album_batches[key] = batch
        else:
            batch = existing
        batch["items"].append({"msg": msg, "tg_side": tg_side})

        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None

        if len(batch["items"]) >= MEDIA_BATCH_MAX_ITEMS:
            self._spawn_tg_album_flush(key, batch)
            return True

        debounce = max(0.0, float(self._tg_album_debounce))
        max_wait = max(debounce, float(self._tg_album_max_wait))
        remaining = max(0.0, max_wait - (now - batch["started_at"]))
        delay = min(debounce, remaining)

        async def _delayed(b: dict = batch, d: float = delay) -> None:
            try:
                if d > 0:
                    await asyncio.sleep(d)
                if self._tg_album_batches.get(key) is b:
                    self._tg_album_batches.pop(key, None)
                    b["timer"] = None
                    await self._run_tg_album_serialized(key, b)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("Telegram album batch send failed for %s -> %s", chat_id, thread_id)

        batch["timer"] = self._spawn_bg(_delayed())
        return True

    def _spawn_tg_album_flush(self, key: tuple[int, str], batch: dict) -> asyncio.Task:
        if self._tg_album_batches.get(key) is batch:
            self._tg_album_batches.pop(key, None)
        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None
        return self._spawn_bg(self._run_tg_album_serialized(key, batch))

    async def _flush_pending_tg_albums(self, chat_id: int, thread_id: str) -> None:
        """Flush any buffered or in-flight Telegram album for `(chat_id, thread_id)` before sending later messages."""
        key = (chat_id, thread_id)
        batch = self._tg_album_batches.pop(key, None)
        if batch is not None:
            old_timer = batch.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            batch["timer"] = None
            await self._run_tg_album_serialized(key, batch)
        elif (inflight := self._tg_album_inflight.get(key)) is not None and not inflight.done():
            try:
                await asyncio.shield(inflight)
            except Exception:
                pass

    async def _run_tg_album_serialized(self, key: tuple[int, str], batch: dict) -> None:
        lock = self._tg_album_locks.setdefault(key, asyncio.Lock())
        cur = asyncio.current_task()
        if cur is not None:
            self._tg_album_inflight[key] = cur
        try:
            async with lock:
                await self._flush_tg_album_batch(key[0], key[1], batch)
        finally:
            if self._tg_album_inflight.get(key) is cur:
                self._tg_album_inflight.pop(key, None)
            if not lock.locked() and key not in self._tg_album_batches and key not in self._tg_album_inflight:
                self._tg_album_locks.pop(key, None)

    def _record_batch_item_outcomes(
        self,
        chat_id: int,
        thread_id: str,
        entries: list[dict],
        outcomes: list[dict],
    ) -> int:
        """Map every accepted `media_batch` item outcome to its corresponding Telegram message. Returns accepted count."""
        accepted = 0
        for out in outcomes:
            if not isinstance(out, dict):
                continue
            try:
                idx = int(out.get("index"))
            except (TypeError, ValueError):
                continue
            if not (0 <= idx < len(entries)):
                continue
            lid = out.get("messageId")
            sid = out.get("serverMessageId")
            st = str(out.get("state") or "")
            if st == "accepted" or lid or sid:
                if st == "accepted":
                    accepted += 1
                tg_msg = entries[idx]["msg"]
                synth = {
                    "localMessageId": lid,
                    "serverMessageId": sid,
                    "result": {"messageIds": [lid] if lid else []},
                }
                self._record_send(chat_id, tg_msg.id, thread_id, synth, media=True, tg_msg_obj=tg_msg)
        return accepted

    async def _resolve_album_quote_ref(
        self, chat_id: int, thread_id: str, entries: list[dict],
    ) -> dict | None:
        for entry in entries:
            if ref := await self._resolve_tg_reply_quote_ref(
                chat_id, thread_id, entry["msg"], tg_side=entry["tg_side"],
            ):
                return ref
        return None

    async def _send_caption_after_album(
        self,
        chat_id: int,
        thread_id: str,
        entries: list[dict],
        key_prefix: str,
        *,
        quote_ref: dict | None = None,
    ) -> bool:
        """Send album caption text(s) after the media batch, carrying `quote_ref` if media did not."""
        caption_parts: list[str] = []
        caption_msg = None
        for entry in entries:
            m = entry["msg"]
            txt = (m.message or "").strip()
            if txt:
                caption_parts.append(txt)
                if caption_msg is None:
                    caption_msg = m
        if not caption_parts or caption_msg is None:
            return False
        full_text = "\n".join(caption_parts)
        wx_text, mentions = await self._prepare_text_for_wx(thread_id, full_text)
        cap_key = f"{key_prefix}-caption"
        result = await self._send_wx_text_with_optional_quote(
            thread_id, wx_text, cap_key, quote_ref, mentions,
        )
        self._record_send(chat_id, caption_msg.id, thread_id, result, tg_msg_obj=caption_msg)
        if result.get("state") not in SEND_OK:
            raw_reason = str(result.get("errorCode") or result.get("reason") or result.get("state"))
            await self._report(
                chat_id,
                await self._bot_reply_id(chat_id, caption_msg.id),
                f"发送相册附言到微信失败：{_format_reason_zh(raw_reason)}",
            )
            return False
        return True

    async def _send_downloaded_items_individually(
        self,
        chat_id: int,
        thread_id: str,
        downloaded: list[tuple[dict, str, Media]],
        *,
        quote_ref: dict | None = None,
    ) -> tuple[bool, bool]:
        """Send non-batchable Telegram album items (e.g. files or single surviving item) one by one.

        Only the first quotable item carries `quote_ref` (matching `media_batch` semantics).
        Returns `(any_ok, quote_handled)`.
        """
        any_ok = False
        quote_handled = False
        quote_attempted = False
        for entry, kind, media in downloaded:
            m = entry["msg"]
            key = f"tg-{chat_id}-{m.id}"
            item_quote = (
                quote_ref
                if (quote_ref and not quote_attempted and kind in QUOTED_MEDIA_SEND_KINDS)
                else None
            )
            if item_quote is not None:
                quote_attempted = True
            try:
                res, handled = await self._send_wx_media_with_optional_quote(
                    thread_id, kind, media, key, item_quote,
                )
                if handled:
                    quote_handled = True
                self._record_send(chat_id, m.id, thread_id, res, media=True, tg_msg_obj=m)
                if res.get("state") in SEND_OK:
                    any_ok = True
                else:
                    raw_reason = str(res.get("errorCode") or res.get("reason") or res.get("state"))
                    await self._report(
                        chat_id,
                        await self._bot_reply_id(chat_id, m.id),
                        f"发送媒体到微信失败：{_format_reason_zh(raw_reason)}",
                    )
            except WeChatError as e:
                await self._report(
                    chat_id,
                    await self._bot_reply_id(chat_id, m.id),
                    f"发送媒体到微信失败：{_format_reason_zh(e.code)}",
                )
        return any_ok, quote_handled

    def _register_media_batch_retry(
        self,
        job_id: str,
        chat_id: int,
        thread_id: str,
        entries: list[dict],
        total_count: int,
    ) -> str:
        token = secrets.token_urlsafe(8)
        while len(self._media_batch_retries) >= _RETRY_CACHE_MAX_ENTRIES:
            self._media_batch_retries.popitem(last=False)
        self._media_batch_retries[token] = {
            "job_id": job_id,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "entries": list(entries),
            "total_count": total_count,
            "created_at": time.time(),
        }
        return token

    async def _flush_tg_album_batch(self, chat_id: int, thread_id: str, batch: dict) -> None:
        from .core import (
            _is_partial_quote_fallback_error,
            _is_quote_fallback_error,
            _result_error_code,
            _strip_quote_partial,
        )

        items: list[dict] = sorted(batch.get("items") or [], key=lambda it: int(it["msg"].id))
        if not items:
            return
        if len(items) == 1:
            one = items[0]
            await self._send_tg_to_wx(chat_id, thread_id, one["msg"], tg_side=one["tg_side"])
            return

        first_msg = items[0]["msg"]
        key = f"tg-batch-{chat_id}-{first_msg.id}-{len(items)}"
        quote_ref = await self._resolve_album_quote_ref(chat_id, thread_id, items)
        self._clear_wx_typing_on_send(thread_id, is_text=False)
        self.pending_sends[thread_id] += 1
        downloaded: list[tuple[dict, str, Media]] = []
        should_trim = False
        try:
            for entry in items:
                m = entry["msg"]
                kind, media = await self._tg_media(m)
                if kind is None or not isinstance(media, Media):
                    await self._report(
                        chat_id,
                        await self._bot_reply_id(chat_id, m.id),
                        f"发送媒体到微信失败：{media}",
                    )
                    continue
                if media.path is not None or media.size >= TRIM_MEDIA_BYTES or kind == "sticker":
                    should_trim = True
                downloaded.append((entry, kind, media))

            if not downloaded:
                return

            all_batchable = all(k in ("image", "video") for _, k, _ in downloaded)
            use_batch = len(downloaded) >= MEDIA_BATCH_MIN_ITEMS and all_batchable
            any_ok = False
            quote_handled = False
            if use_batch:
                batch_entries = [entry for entry, _, _ in downloaded]
                batch_payload = [(k, med) for _, k, med in downloaded]
                as_set = len(batch_payload) >= MEDIA_BATCH_SET_MIN_ITEMS
                res: dict | None = None
                if quote_ref:
                    source_ids: list[str] = []
                    uploads_consumed = False
                    quote_handled = True
                    attempts: list[tuple[dict | None, str]] = [(quote_ref, key)]
                    if "partial" in quote_ref:
                        attempts.append((_strip_quote_partial(quote_ref), key + "-whole"))
                    attempts.append((None, key + "-plain"))
                    try:
                        for _, med in batch_payload:
                            source_ids.append((await self.wx.upload_media(med))["id"])
                        idx = 0
                        while idx < len(attempts):
                            cur_quote, cur_key = attempts[idx]
                            reuse_ids = None if uploads_consumed else source_ids
                            try:
                                res = await self.wx.send_media_batch(
                                    thread_id, batch_payload, cur_key, as_set=as_set,
                                    quote_ref=cur_quote, source_ids=reuse_ids,
                                )
                                if reuse_ids is not None:
                                    uploads_consumed = True
                            except WeChatError as e:
                                if cur_quote is not None and _is_partial_quote_fallback_error(e, cur_quote):
                                    log.info(
                                        "WeChat refused partial media_batch quote (%s); retrying as whole-message quote",
                                        e.code,
                                    )
                                    idx += 1
                                    continue
                                if cur_quote is not None and _is_quote_fallback_error(e):
                                    log.info(
                                        "WeChat refused media_batch quote (%s); retrying media_batch without quote",
                                        e.code,
                                    )
                                    idx = len(attempts) - 1
                                    continue
                                log.warning("Telegram -> WeChat media_batch failed (key=%s): %s", cur_key, e)
                                await self._report(
                                    chat_id,
                                    await self._bot_reply_id(chat_id, first_msg.id),
                                    f"发送批量媒体到微信失败：{_format_reason_zh(e.code)}",
                                )
                                res = None
                                break
                            if cur_quote is not None and res.get("state") == "failed":
                                err_code = _result_error_code(res)
                                if "partial" in cur_quote and err_code in PARTIAL_QUOTE_ERROR_CODES:
                                    log.info(
                                        "Partial media_batch quote failed (%s); retrying as whole-message quote",
                                        err_code,
                                    )
                                    idx += 1
                                    continue
                                if err_code in QUOTE_ERROR_CODES:
                                    log.info(
                                        "Quoted media_batch send failed (%s); retrying without quote",
                                        err_code,
                                    )
                                    idx = len(attempts) - 1
                                    continue
                            break
                    finally:
                        if not uploads_consumed:
                            for sid in source_ids:
                                await self.wx.release_upload(sid)
                else:
                    try:
                        res = await self.wx.send_media_batch(thread_id, batch_payload, key, as_set=as_set)
                    except WeChatError as e:
                        log.warning("Telegram -> WeChat media_batch failed (key=%s): %s", key, e)
                        await self._report(
                            chat_id,
                            await self._bot_reply_id(chat_id, first_msg.id),
                            f"发送批量媒体到微信失败：{_format_reason_zh(e.code)}",
                        )

                if res is not None:
                    res_body = res.get("result") if isinstance(res.get("result"), dict) else {}
                    outcomes = list(res_body.get("items") or [])
                    accepted = self._record_batch_item_outcomes(chat_id, thread_id, batch_entries, outcomes)
                    any_ok = accepted > 0 or res.get("state") in SEND_OK
                    job_state = str(res.get("state") or "")
                    job_id = str(res.get("id") or "").strip()
                    if job_state not in SEND_OK or (outcomes and accepted < len(batch_entries)):
                        has_retryable = any(
                            isinstance(o, dict) and o.get("retryable") and o.get("state") in ("failed", "cancelled")
                            for o in outcomes
                        )
                        token = (
                            self._register_media_batch_retry(
                                job_id, chat_id, thread_id, batch_entries, len(batch_entries),
                            )
                            if (job_id and has_retryable)
                            else None
                        )
                        summary_text, buttons, all_ok, _ = _summarize_batch_outcomes(
                            outcomes, len(batch_entries), job_state=job_state, retry_token=token,
                        )
                        if not all_ok:
                            reply_id = await self._bot_reply_id(chat_id, first_msg.id)
                            await self.bot.send_message(
                                chat_id,
                                summary_text,
                                reply_to=reply_id,
                                buttons=buttons,
                                parse_mode="html",
                                link_preview=False,
                            )
            else:
                any_ok, quote_handled = await self._send_downloaded_items_individually(
                    chat_id, thread_id, downloaded, quote_ref=quote_ref,
                )

            cap_quote = None if quote_handled else quote_ref
            cap_ok = (
                await self._send_caption_after_album(chat_id, thread_id, items, key, quote_ref=cap_quote)
                if any_ok else False
            )
            if (any_ok or cap_ok) and self.cfg.bridge.mark_read_on_reply:
                try:
                    await self.wx.mark_read(thread_id)
                except Exception:
                    pass
        except Exception as e:
            log.exception("Telegram -> WeChat album batch failed")
            err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            await self._report(
                chat_id,
                await self._bot_reply_id(chat_id, first_msg.id),
                f"发送批量媒体到微信失败：{err_detail}",
            )
        finally:
            for _, _, med in downloaded:
                med.close()
            downloaded.clear()
            if should_trim:
                maybe_trim_memory()
            self.pending_sends[thread_id] -= 1

    async def _on_media_batch_retry_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        ctx = self._media_batch_retries.get(token)
        if ctx is None:
            await event.answer("该批量发送重试记录已过期", alert=True)
            return
        job_id = ctx["job_id"]
        if job_id in self._media_batch_retry_busy:
            await event.answer("正在重试中，请稍候…")
            return
        self._media_batch_retry_busy.add(job_id)
        thread_id = ctx["thread_id"]
        chat_id = ctx["chat_id"]
        entries = ctx["entries"]
        total_count = ctx["total_count"]
        await event.answer("正在原组内重试失败项…")
        try:
            await event.edit("🔄 正在原组内重试失败项…", buttons=None, parse_mode="html", link_preview=False)
        except Exception as edit_err:
            log.debug("media_batch retry progress edit failed: %s", edit_err)
        self.pending_sends[thread_id] += 1
        try:
            res = await self.wx.retry_media_job(job_id)
        except WeChatError as e:
            log.warning("media_batch retry %s failed: %s", job_id, e)
            keep_btn = (
                [[Button.inline("🔄 重试失败项", f"mbretry:{token}".encode("utf-8"))]]
                if e.retryable
                else None
            )
            if not e.retryable:
                self._media_batch_retries.pop(token, None)
            try:
                await event.edit(
                    f"⚠️ 批量媒体重试失败：{_esc(_format_reason_zh(e.code))}",
                    buttons=keep_btn,
                    parse_mode="html",
                    link_preview=False,
                )
            except Exception as edit_err:
                log.debug("media_batch retry error edit failed: %s", edit_err)
            return
        except Exception as e:
            log.exception("media_batch retry %s raised", job_id)
            try:
                await event.edit(
                    f"⚠️ 批量媒体重试异常：{_esc(str(e) or type(e).__name__)}",
                    buttons=[[Button.inline("🔄 重试失败项", f"mbretry:{token}".encode("utf-8"))]],
                    parse_mode="html",
                    link_preview=False,
                )
            except Exception as edit_err:
                log.debug("media_batch retry exception edit failed: %s", edit_err)
            return
        finally:
            self.pending_sends[thread_id] -= 1
            self._media_batch_retry_busy.discard(job_id)

        res_body = res.get("result") if isinstance(res.get("result"), dict) else {}
        outcomes = list(res_body.get("items") or [])
        self._record_batch_item_outcomes(chat_id, thread_id, entries, outcomes)
        job_state = str(res.get("state") or "")
        summary_text, buttons, all_ok, retryable_count = _summarize_batch_outcomes(
            outcomes,
            total_count,
            job_state=job_state,
            retry_token=token,
        )
        if all_ok or retryable_count == 0:
            self._media_batch_retries.pop(token, None)
        try:
            await event.edit(summary_text, buttons=buttons, parse_mode="html", link_preview=False)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            log.info("Could not update media batch retry card %s: %s", job_id, e)

    # ======================================================================
    # Direction B: WeChat -> Telegram (`mediaGroup`)
    # ======================================================================
    @staticmethod
    def _extract_wx_media_group(msg: dict) -> tuple[str, int] | None:
        """Return `(group_id, expected_count)` for a groupable WeChat image/video message, else None."""
        if msg.get("type") not in (IMAGE, VIDEO) or msg.get("recall"):
            return None
        mg = msg.get("mediaGroup")
        if not isinstance(mg, dict):
            return None
        mg_id = str(mg.get("id") or "").strip()
        if not mg_id:
            return None
        try:
            count = int(mg.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        if count == 1:
            return None
        return mg_id, max(0, count)

    async def _maybe_buffer_wx_media_group(self, chat: int, thread: dict, msg: dict) -> bool:
        """Buffer a WeChat `mediaGroup` photo/video member for album delivery. Returns True if buffered."""
        thread_id = msg["threadId"]
        mg_info = self._extract_wx_media_group(msg)
        if mg_info is None:
            await self._flush_wx_media_groups_for_thread(thread_id, propagate_deferred=True)
            return False

        mg_id, expected_count = mg_info
        # Flush any DIFFERENT buffered media group in the same thread first to preserve order.
        await self._flush_wx_media_groups_for_thread(thread_id, exclude_group_id=mg_id, propagate_deferred=True)

        key = (thread_id, mg_id)
        mid = str(msg.get("id") or "")
        if mid:
            self._buffered_wx_group_msgs.add(mid)

        now = time.monotonic()
        buf = self._wx_media_groups.get(key)
        if buf is None:
            buf = {
                "chat": chat,
                "thread": thread,
                "thread_id": thread_id,
                "mg_id": mg_id,
                "expected_count": expected_count,
                "items": [],
                "started_at": now,
                "timer": None,
            }
            self._wx_media_groups[key] = buf
        else:
            if expected_count > buf["expected_count"]:
                buf["expected_count"] = expected_count
        buf["items"].append((len(buf["items"]), msg))

        old_timer = buf.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        buf["timer"] = None

        if buf["expected_count"] >= 2 and len(buf["items"]) >= buf["expected_count"]:
            self._spawn_wx_media_group_flush(key, buf)
            return True

        idle = max(0.0, float(self._wx_group_idle))
        max_wait = max(idle, float(self._wx_group_max_wait))
        remaining = max(0.0, max_wait - (now - buf["started_at"]))
        delay = min(idle, remaining)

        async def _delayed(b: dict = buf, d: float = delay) -> None:
            try:
                if d > 0:
                    await asyncio.sleep(d)
                if self._wx_media_groups.get(key) is b:
                    self._wx_media_groups.pop(key, None)
                    b["timer"] = None
                    cur = asyncio.current_task()
                    if cur is not None:
                        self._wx_group_inflight.setdefault(thread_id, set()).add(cur)
                    try:
                        await self._run_wx_media_group_serialized(thread_id, b)
                    finally:
                        if cur is not None:
                            self._discard_wx_group_inflight(thread_id, cur)
            except asyncio.CancelledError:
                return
            except Exception:
                log.exception("WeChat media group flush failed for %s/%s", thread_id, mg_id)

        buf["timer"] = self._spawn_bg(_delayed())
        return True

    def _spawn_wx_media_group_flush(self, key: tuple[str, str], buf: dict) -> asyncio.Task:
        if self._wx_media_groups.get(key) is buf:
            self._wx_media_groups.pop(key, None)
        old_timer = buf.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        buf["timer"] = None
        thread_id = buf["thread_id"]
        task = self._spawn_bg(self._run_wx_media_group_serialized(thread_id, buf))
        bucket = self._wx_group_inflight.setdefault(thread_id, set())
        bucket.add(task)
        task.add_done_callback(lambda t, tid=thread_id: self._discard_wx_group_inflight(tid, t))
        return task

    def _discard_wx_group_inflight(self, thread_id: str, task: asyncio.Task) -> None:
        if bucket := self._wx_group_inflight.get(thread_id):
            bucket.discard(task)
            if not bucket:
                self._wx_group_inflight.pop(thread_id, None)

    async def _flush_wx_media_groups_for_thread(
        self, thread_id: str, *, exclude_group_id: str | None = None, propagate_deferred: bool = False,
    ) -> None:
        """Flush buffered and in-flight WeChat media groups for `thread_id` (preserving chat chronology)."""
        to_flush: list[dict] = []
        for k in list(self._wx_media_groups):
            tid, gid = k
            if tid != thread_id or (exclude_group_id is not None and gid == exclude_group_id):
                continue
            buf = self._wx_media_groups.pop(k, None)
            if buf is None:
                continue
            old_timer = buf.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            buf["timer"] = None
            to_flush.append(buf)
        for buf in to_flush:
            await self._run_wx_media_group_serialized(thread_id, buf, propagate_transient=propagate_deferred)
        if exclude_group_id is None and (inflight := list(self._wx_group_inflight.get(thread_id) or ())):
            pending = [t for t in inflight if not t.done()]
            if pending:
                before_outbox = self.store.outbox_count() if getattr(self, "_outbox_enabled", False) else 0
                await asyncio.gather(*(asyncio.shield(t) for t in pending), return_exceptions=True)
                if (
                    propagate_deferred
                    and getattr(self, "_outbox_enabled", False)
                    and self.store.outbox_count() > before_outbox
                    and thread_id in getattr(self, "_dirty_outbox_sessions", ())
                ):
                    raise SessionDeferredError(thread_id)

    def _requeue_wx_media_group(
        self, ordered_msgs: list[dict], thread_id: str, *, exc: BaseException | None = None,
    ) -> int:
        """Persist every still-unmapped member of a failed/pending WeChat media group to `tg_outbox`."""
        if not getattr(self, "_outbox_enabled", False):
            return 0
        queued = 0
        first_exc = exc
        for m in ordered_msgs:
            mid = str(m.get("id") or "").strip()
            if not mid or self.store.seen_wx_msg(mid):
                continue
            ev = {
                "kind": "message.committed",
                "createdAt": m.get("createdAt"),
                "data": {
                    "messageId": mid,
                    "threadId": thread_id,
                    "origin": "live",
                    "direction": m.get("direction") or "incoming",
                },
            }
            self._enqueue_outbox_event(ev, session_key=thread_id, exc=first_exc)
            first_exc = None
            queued += 1
        return queued

    def _ordered_wx_media_group_msgs(self, buf: dict) -> list[dict]:
        raw_items: list[tuple[int, dict]] = list(buf.get("items") or [])
        return [
            m for _, m in sorted(
                raw_items,
                key=lambda pair: (
                    _numeric_server_id_key(pair[1]),
                    str(pair[1].get("createdAt") or ""),
                    pair[0],
                ),
            )
        ]

    def _persist_buffered_wx_media_groups(self) -> int:
        """Persist all still-buffered and in-flight WeChat media groups into `tg_outbox` during shutdown."""
        total = 0
        pending_bufs: list[dict] = []
        for key in list(self._wx_media_groups):
            buf = self._wx_media_groups.pop(key, None)
            if buf is None:
                continue
            old_timer = buf.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            buf["timer"] = None
            pending_bufs.append(buf)
        for bid in list(self._wx_group_active_bufs):
            buf = self._wx_group_active_bufs.pop(bid, None)
            if buf is not None:
                pending_bufs.append(buf)
        for buf in pending_bufs:
            ordered_msgs = self._ordered_wx_media_group_msgs(buf)
            total += self._requeue_wx_media_group(ordered_msgs, buf["thread_id"])
            for m in ordered_msgs:
                if mid := str(m.get("id") or ""):
                    self._buffered_wx_group_msgs.discard(mid)
        return total

    async def _run_wx_media_group_serialized(
        self, thread_id: str, buf: dict, *, propagate_transient: bool = False,
    ) -> None:
        bid = id(buf)
        self._wx_group_active_bufs[bid] = buf
        lock = self._wx_group_locks.setdefault(thread_id, asyncio.Lock())
        try:
            async with lock:
                await self._deliver_wx_media_group(buf, propagate_transient=propagate_transient)
        except asyncio.CancelledError:
            if getattr(self, "_outbox_enabled", False):
                self._requeue_wx_media_group(self._ordered_wx_media_group_msgs(buf), thread_id)
            raise
        finally:
            self._wx_group_active_bufs.pop(bid, None)
            if not lock.locked() and not any(tid == thread_id for tid, _ in self._wx_media_groups):
                self._wx_group_locks.pop(thread_id, None)

    async def _build_tg_album_entry(self, chat_id: int, msg: dict, media: Media) -> tuple[Any, list[io.BytesIO]]:
        """Convert one downloaded WeChat image/video into an item suitable for `self.bot.send_file([...])`."""
        is_video = msg.get("type") == VIDEO or media.mime.startswith("video/")
        extra_bufs: list[io.BytesIO] = []
        if isinstance(self.bot, TelegramClient):
            f = media.tg_file()
            if not is_video:
                return f, extra_bufs
            vmeta = await stickers.run_in_media_executor(
                lambda: stickers.extract_video_meta_and_thumb(media.data, media.filename, path=media.path)
            )
            uploaded = None
            if media.path is not None:
                uploaded, _ = await tgtransfer.upload_file_parallel(
                    self.bot, media.path, media.filename, media.size,
                    max_workers=self.cfg.bridge.tg_transfer_workers,
                )
            if uploaded is None:
                uploaded = await self.bot.upload_file(f, file_name=media.filename or "video.mp4")
            attrs: list[Any] = [types.DocumentAttributeFilename(file_name=media.filename or "video.mp4")]
            thumb_up = None
            if vmeta is not None:
                vw, vh, vdur, vthumb = vmeta
                attrs.insert(
                    0,
                    types.DocumentAttributeVideo(duration=round(vdur, 2), w=vw, h=vh, supports_streaming=True),
                )
                if vthumb:
                    thumb_up = await self.bot.upload_file(vthumb, file_name="thumb.jpg")
            else:
                attrs.insert(0, types.DocumentAttributeVideo(duration=0.0, w=0, h=0, supports_streaming=True))
            return (
                types.InputMediaUploadedDocument(
                    file=uploaded,
                    mime_type=media.mime or "video/mp4",
                    attributes=attrs,
                    thumb=thumb_up,
                    nosound_video=True,
                ),
                extra_bufs,
            )

        # BotApiClient (and FakeBot): pass structured AlbumMediaItem so mixed photo+video albums carry full metadata.
        f = media.tg_file()
        if not is_video:
            return AlbumMediaItem(file=f, kind="photo", mime_type=media.mime or "image/jpeg"), extra_bufs
        vmeta = await stickers.run_in_media_executor(
            lambda: stickers.extract_video_meta_and_thumb(media.data, media.filename, path=media.path)
        )
        width = height = duration = None
        thumb_bio = None
        if vmeta is not None:
            vw, vh, vdur, vthumb = vmeta
            width = int(vw) if vw > 0 else None
            height = int(vh) if vh > 0 else None
            duration = int(round(vdur)) if vdur >= 0 else None
            if vthumb:
                thumb_bio = io.BytesIO(vthumb)
                thumb_bio.name = "thumb.jpg"
                extra_bufs.append(thumb_bio)
        return (
            AlbumMediaItem(
                file=f,
                kind="video",
                mime_type=media.mime or "video/mp4",
                width=width,
                height=height,
                duration=duration,
                supports_streaming=True,
                thumb=thumb_bio,
            ),
            extra_bufs,
        )

    async def _deliver_wx_media_group(self, buf: dict, *, propagate_transient: bool = False) -> None:
        chat: int = buf["chat"]
        thread: dict = buf["thread"]
        raw_items: list[tuple[int, dict]] = list(buf.get("items") or [])
        mids = [str(m.get("id") or "") for _, m in raw_items if m.get("id")]
        if not raw_items:
            return

        # Sort by numeric serverId (matching agent-wechat v4.8.0 #1273), then createdAt, then arrival index.
        ordered_msgs = [
            m for _, m in sorted(
                raw_items,
                key=lambda pair: (
                    _numeric_server_id_key(pair[1]),
                    str(pair[1].get("createdAt") or ""),
                    pair[0],
                ),
            )
        ]

        downloaded_media: list[Media] = []
        should_trim = False
        try:
            if len(ordered_msgs) == 1:
                await self.forward_to_tg(chat, thread, ordered_msgs[0])
                log.info("Forwarded single WeChat media group member %s to Telegram %s", ordered_msgs[0]["id"], chat)
                return

            first_msg = ordered_msgs[0]
            outgoing = self._is_user_outgoing(first_msg)
            silent = outgoing and self.cfg.bridge.outgoing_silent
            header = await self._msg_header(thread, first_msg)
            quote_msg = next((m for m in ordered_msgs if isinstance(m.get("quote"), dict)), first_msg)
            reply_to, prefix = await self._resolve_quote(chat, quote_msg)
            dl_cap = self._wx_to_tg_max_media
            has_ffmpeg = stickers.find_ffmpeg() is not None

            async def _dl_one(idx: int, m: dict) -> tuple[int, dict, Media | str]:
                t = m.get("type")
                try:
                    async with self._media_dl_sem:
                        med = await self.wx.download_media(
                            m, dl_cap, raw_wxgf=False, preview_only=(t == IMAGE and not has_ffmpeg),
                        )
                except WeChatError as e:
                    med = e.code
                if isinstance(med, str):
                    med = self._format_dl_too_big(med, dl_cap)
                    log.info("Could not download grouped WeChat media %s (type %s): %s", m["id"], t, med)
                return idx, m, med

            dl_results = await asyncio.gather(*(_dl_one(i, m) for i, m in enumerate(ordered_msgs)))
            ok_entries: list[tuple[int, dict, Media]] = []
            failed_entries: list[tuple[int, dict, str]] = []
            for idx, m, med in dl_results:
                if isinstance(med, Media):
                    downloaded_media.append(med)
                    if med.path is not None or med.size >= TRIM_MEDIA_BYTES:
                        should_trim = True
                    ok_entries.append((idx, m, med))
                else:
                    failed_entries.append((idx, m, str(med)))

            first_caption_full = (header + prefix).rstrip("\n")
            first_caption = _chunks(first_caption_full, TG_CAPTION_LIMIT)[0] if first_caption_full else ""

            # Split into sequential chunks of at most 10 items (Telegram sendMediaGroup cap).
            chunks = [
                ok_entries[i:i + TG_MEDIA_GROUP_MAX_ITEMS]
                for i in range(0, len(ok_entries), TG_MEDIA_GROUP_MAX_ITEMS)
            ]

            for chunk_idx, chunk in enumerate(chunks):
                if len(chunk) == 1:
                    _, one_msg, one_med = chunk[0]
                    c_header = header if chunk_idx == 0 else ""
                    c_prefix = prefix if chunk_idx == 0 else ""
                    c_reply = reply_to if chunk_idx == 0 else None
                    sent_one = await self._send_tg(chat, thread, c_header, c_prefix, one_msg, one_med, c_reply, silent)
                    self._map_wx_to_tg_messages(chat, one_msg, sent_one)
                    self.forwarded += 1
                    continue

                chunk_caption = first_caption if chunk_idx == 0 else ""
                chunk_reply = reply_to if chunk_idx == 0 else None
                sent_album = await self._send_wx_album_chunk(
                    chat, thread, chunk, caption=chunk_caption, reply_to=chunk_reply, silent=silent,
                )
                if sent_album is None:
                    # Telegram refused the album as a group; fall back to sending each item individually.
                    for item_pos, (_, m_item, med_item) in enumerate(chunk):
                        use_hdr = header if (chunk_idx == 0 and item_pos == 0) else ""
                        use_pfx = prefix if (chunk_idx == 0 and item_pos == 0) else ""
                        use_rep = reply_to if (chunk_idx == 0 and item_pos == 0) else None
                        sent_fb = await self._send_tg(
                            chat, thread, use_hdr, use_pfx, m_item, med_item, use_rep, silent,
                        )
                        self._map_wx_to_tg_messages(chat, m_item, sent_fb)
                        self.forwarded += 1
                else:
                    for i, (_, m_item, _) in enumerate(chunk):
                        if i < len(sent_album):
                            self._map_wx_to_tg_messages(chat, m_item, [sent_album[i]])
                        elif sent_album:
                            self._map_wx_to_tg_messages(chat, m_item, [sent_album[0]])
                    self.forwarded += len(chunk)

            if failed_entries:
                lines = []
                for idx, m_fail, reason in failed_entries:
                    kind_label = "视频" if m_fail.get("type") == VIDEO else "图片"
                    why = MEDIA_REASONS.get(reason, reason)
                    lines.append(f"• 第 {idx + 1} 项 [{kind_label}] 无法获取：{_esc(why)}")
                prefix_hdr = (header + prefix) if not ok_entries else ""
                notice = f"{prefix_hdr}⚠️ 媒体组中有 {len(failed_entries)} 项无法获取：\n" + "\n".join(lines)
                sent_notice = await self._with_dest_recovery(
                    chat,
                    thread,
                    lambda cid: self.bot.send_message(
                        cid, notice, parse_mode="html", reply_to=reply_to if not ok_entries else self._topic_for(cid, thread["id"]),
                        silent=silent, link_preview=False,
                    ),
                )
                if sent_notice is not None:
                    actual_chat, notice_msg = sent_notice
                    for _, m_fail, _ in failed_entries:
                        self._map_wx_to_tg_messages(actual_chat, m_fail, [notice_msg])
                self.forwarded += len(failed_entries)

            log.info(
                "Forwarded WeChat media group %s (%d items, %d ok, %d failed) from %s to Telegram %s",
                buf["mg_id"], len(ordered_msgs), len(ok_entries), len(failed_entries), thread["id"], chat,
            )
        except asyncio.CancelledError:
            if getattr(self, "_outbox_enabled", False):
                self._requeue_wx_media_group(ordered_msgs, thread["id"])
            raise
        except Exception as e:
            if getattr(self, "_outbox_enabled", False) and is_transient_tg_error(e):
                queued = self._requeue_wx_media_group(ordered_msgs, thread["id"], exc=e)
                log.warning(
                    "WeChat media group %s flush hit transient Telegram error (%s); requeued %d item(s)",
                    buf["mg_id"], type(e).__name__, queued,
                )
                if propagate_transient:
                    raise
                return
            raise
        finally:
            for med in downloaded_media:
                med.close()
            downloaded_media.clear()
            for mid in mids:
                self._buffered_wx_group_msgs.discard(mid)
            if should_trim:
                maybe_trim_memory()

    async def _send_wx_album_chunk(
        self,
        chat: int,
        thread: dict,
        chunk: list[tuple[int, dict, Media]],
        *,
        caption: str,
        reply_to: int | None,
        silent: bool,
    ) -> list | None:
        """Send 2..10 downloaded WeChat photos/videos as one Telegram `sendMediaGroup`. Returns None on fallback."""
        from .core import _dead_chat, _topic_gone

        async def go(chat_id: int) -> list | None:
            top = self._topic_for(chat_id, thread["id"])
            reply = reply_to if reply_to is not None else top
            built_items: list[Any] = []
            extra_bufs: list[io.BytesIO] = []
            try:
                for _, m_item, med_item in chunk:
                    entry, bufs = await self._build_tg_album_entry(chat_id, m_item, med_item)
                    built_items.append(entry)
                    extra_bufs.extend(bufs)
                captions = [caption] + [""] * (len(built_items) - 1) if caption else None
                res = await self.bot.send_file(
                    chat_id,
                    built_items,
                    caption=captions,
                    parse_mode="html",
                    reply_to=reply,
                    silent=silent,
                    supports_streaming=True,
                )
                return list(res) if isinstance(res, list) else [res]
            except BotApiFileTooBigError:
                log.info("Grouped WeChat media chunk exceeded Bot API size limit; falling back to individual sends")
                return None
            except errors.RPCError as e:
                if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e):
                    raise
                log.info("Telegram refused grouped WeChat media album (%s); falling back to individual sends", e)
                return None
            finally:
                for b in extra_bufs:
                    b.close()

        res = await self._with_dest_recovery(chat, thread, go)
        return res[1] if res is not None else None

    async def _with_dest_recovery(self, chat: int, thread: dict, fn):
        """Run `fn(chat_id)`, recreating a deleted Telegram group/topic once if needed."""
        try:
            return chat, await fn(chat)
        except Exception as e:
            if not await self._drop_dead_dest(chat, thread, e):
                raise
            new_chat = await self.ensure_chat(thread)
            if not new_chat:
                return None
            return new_chat, await fn(new_chat)

    def _map_wx_to_tg_messages(self, chat: int, msg: dict, sent: list) -> None:
        from .core import _fingerprint

        for m in sent:
            self.store.map_message(chat, "bot", m.id, msg["threadId"], msg["id"], msg.get("serverId"))
            if chat < -1000000000000:
                self.store.map_message(chat, "user", m.id, msg["threadId"], msg["id"], msg.get("serverId"))
            self._index_tg_fwd_msg(
                chat, "bot", m, msg["threadId"], msg["id"], msg.get("serverId"), sender_kind="bot",
            )
            if not self.bot_only:
                self._pair(chat, _fingerprint(m), bot=(msg["threadId"], msg["id"], msg.get("serverId")))
