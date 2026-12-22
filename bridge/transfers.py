"""WeChat Pay transfer listing and accept/refuse actions (agent-wechat >= 4.1.0).

Supports two entry points:
1. Inline buttons directly on incoming pending transfer messages in bridged chats/topics
   (persistent callback data survives restarts, with a two-step confirmation guard since
   accepting/refusing moves real money).
2. `/transfers [in|out|all]` in private chat (or scoped to the current bridged chat) to
   list pending transfers and inspect, accept, or refund received ones.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from telethon import Button, errors

from . import cards
from .formatting import (
    MEDIA_REASONS,
    TG_CAPTION_LIMIT,
    _chunks,
    _esc,
    _fmt_wx_text,
    _normalize_wx_text,
    _short,
    _transfer_status_label,
)
from .red_packets import _COMMON_PAY_ERRORS, _cb_msg_id, _resolve_bridged_pay_targets
from .wechat import (
    _CHINA_TZ,
    Media,
    WeChatError,
    _parse_msg_ts,
    is_group_id,
    is_transfer_message,
)

log = logging.getLogger("transfers")

PENDING_TRANSFER_STATUSES = frozenset({"pending", "pending_delayed"})
TRANSFERS_PAGE_SIZE = 10

TRANSFER_ERRORS = {
    **_COMMON_PAY_ERRORS,
    "forbidden": "daemon 令牌没有 admin 权限，无法执行收款或退还（请给桥接用的令牌加上 admin 范围）",
    "insufficient_scope": "daemon 令牌没有 admin 权限，无法执行收款或退还（请给桥接用的令牌加上 admin 范围）",
    "transfer_status_unavailable": "暂时无法向微信查询转账状态，未执行收退操作，请稍后重试",
    "transfer_target_unavailable": "该消息不是当前可处理的待收款转账（可能已处理、已过期或不是发给你的）",
    "operation_in_progress": "当前已有另一笔转账正在处理中，请稍候再试",
    "not_found": "找不到该转账记录（可能尚未同步）",
}

_DIR_RECEIVED = frozenset({"received", "in", "recv", "收", "收款", "待收", "待收款"})
_DIR_SENT = frozenset({"sent", "out", "发", "发出", "待对方", "待对方收款"})
_DIR_ALL = frozenset({"", "all", "全部"})


def _transfer_api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in TRANSFER_ERRORS:
        return TRANSFER_ERRORS["forbidden"]
    if e.status == 404 and e.code not in TRANSFER_ERRORS:
        return TRANSFER_ERRORS["not_found"]
    return TRANSFER_ERRORS.get(e.code) or MEDIA_REASONS.get(e.code) or e.code


def _format_transfer_expiry(expires_at: str | None, *, now: float | None = None) -> str:
    """Format an ISO-8601 transfer `expiresAt` timestamp into a compact Chinese hint."""
    ts = _parse_msg_ts(expires_at)
    if ts <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    rem = int(ts - cur)
    if rem <= 0:
        return "已过期"
    if rem < 3600:
        mins = max(1, (rem + 59) // 60)
        return f"约 {mins} 分钟后过期"
    if rem < 86400:
        hours = rem // 3600
        mins = (rem % 3600) // 60
        return f"约 {hours} 小时 {mins} 分钟后过期" if mins else f"约 {hours} 小时后过期"
    return datetime.fromtimestamp(ts, tz=_CHINA_TZ).strftime("%m-%d %H:%M 过期")


def _parse_transfer_args(raw: str, *, allow_all_scope: bool = False) -> tuple[str | None, bool, bool]:
    """Parse `/transfers` args into `(direction, all_scope, invalid)`.

    `direction` is `"received"`, `"sent"`, or `None` (both).
    When `allow_all_scope` is True (inside a bridged chat), `"all"` / `"全部"` expands beyond that chat.
    """
    direction: str | None = None
    all_scope = False
    tokens = [tok.strip().lower() for tok in (raw or "").split() if tok.strip()]
    for tok in tokens:
        if tok in _DIR_RECEIVED:
            direction = "received"
        elif tok in _DIR_SENT:
            direction = "sent"
        elif tok in _DIR_ALL:
            if allow_all_scope:
                all_scope = True
        else:
            return None, False, True
    return direction, all_scope, False


def _persistent_transfer_buttons(message_id: str) -> list:
    """Build persistent `[收款, 退还]` buttons that stay valid across bridge restarts."""
    mid = (message_id or "").strip()
    acc_cb = f"txa:{mid}".encode("utf-8")
    ref_cb = f"txr:{mid}".encode("utf-8")
    if len(acc_cb) > 64:
        acc_cb = b"txa:"
    if len(ref_cb) > 64:
        ref_cb = b"txr:"
    return [
        [Button.inline("💰 收款", acc_cb)],
        [Button.inline("↩️ 退还", ref_cb)],
    ]


def _resolved_transfer_status(action: str, res: dict) -> str:
    """Best `TransferStatus` value to overlay on a message summary after an action."""
    tstatus = str(res.get("transferStatus") or "").strip()
    if tstatus and tstatus not in ("pending", "pending_delayed", "unknown"):
        return tstatus
    if str(res.get("outcome") or "") == "done":
        return "accepted" if action == "accept" else "rejected"
    return ""


def _describe_transfer_result(action: str, res: dict) -> tuple[bool, str, str]:
    """Turn a `TransferActionResult` into `(settled_or_done, short_toast, html_detail)`."""
    act_label = "收款" if action == "accept" else "退还"
    outcome = str(res.get("outcome") or "unknown").strip()
    tstatus = str(res.get("transferStatus") or "").strip()
    status_label = _transfer_status_label(tstatus, outgoing=False)

    if outcome == "done":
        if action == "accept":
            if tstatus == "accepted_delayed":
                return True, "✅ 已确认收款（延迟到账）", "✅ <b>已确认收款</b>（延迟到账处理中）"
            return True, "✅ 已收款", "✅ <b>已收款</b>"
        return True, "↩️ 已退还转账", "↩️ <b>已将转账退还给对方</b>"

    if outcome == "settled":
        suffix = f"（{status_label}）" if status_label else ""
        return True, f"该转账已处理{suffix}", f"ℹ️ 该转账已处理，未重复执行{suffix}。"

    if outcome == "refused":
        if res.get("refusal") == "real_name_required":
            return False, "未完成微信支付实名认证", f"⚠️ {TRANSFER_ERRORS['real_name_required']}"
        wx_msg = str(res.get("errorMessage") or "").strip()
        retcode = str(res.get("retcode") or "").strip()
        code_part = f"（错误码 {retcode}）" if retcode else ""
        if wx_msg:
            return False, f"微信拒绝了{act_label}", f"⚠️ 微信拒绝了{act_label}：{_esc(wx_msg)}{_esc(code_part)}"
        return False, f"微信拒绝了{act_label}", f"⚠️ 微信拒绝了{act_label}{_esc(code_part)}。"

    return (
        False,
        "未收到微信回执，请在手机微信确认",
        (
            f"⚠️ {act_label}请求已发送，但未收到微信回执，当前仍显示待处理。"
            "请先在手机微信上确认后再试（再次点击会先查询状态，不会重复执行）。"
        ),
    )


class TransfersMixin:
    """Pending WeChat transfer list and accept/refuse actions. Mixed into Bridge."""

    def _is_actionable_transfer(self, msg: dict) -> bool:
        """True when `msg` is a pending transfer received by this account that we can accept or refuse."""
        if not is_transfer_message(msg):
            return False
        if not str(msg.get("id") or "").strip():
            return False
        if msg.get("direction") == "outgoing":
            return False
        summary = msg.get("summary") or {}
        status = str(summary.get("status") or "").strip()
        if status not in PENDING_TRANSFER_STATUSES:
            return False
        self_id = self._self_wxid
        payer = str(summary.get("payerId") or "").strip()
        if self_id and payer and payer == self_id:
            return False
        recipient = str(summary.get("recipientId") or "").strip()
        thread_id = str(msg.get("threadId") or "")
        is_group = (summary.get("isGroup") is True) or is_group_id(thread_id)
        if is_group:
            # Group transfers always name their receiver; never attach buttons to someone else's transfer.
            return bool(self_id and recipient == self_id)
        if recipient and self_id:
            return recipient == self_id
        return True

    async def _transfer_buttons(self, msg: dict) -> list | None:
        """Inline `[收款, 退还]` buttons for an actionable incoming transfer message, else None."""
        if not is_transfer_message(msg) or msg.get("direction") == "outgoing":
            return None
        summary = msg.get("summary") or {}
        thread_id = str(msg.get("threadId") or "")
        if ((summary.get("isGroup") is True) or is_group_id(thread_id)) and not self._self_wxid:
            await self._resolve_self_wxid()
        if not self._is_actionable_transfer(msg):
            return None
        return _persistent_transfer_buttons(str(msg.get("id") or ""))

    async def _edit_transfer_msg_buttons(
        self, chat_id: int, msg_id: int, buttons, *, raise_transient: bool = False,
    ) -> None:
        try:
            await self.bot.edit_message(chat_id, msg_id, None, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            if raise_transient:
                from .outbox import is_transient_tg_error
                if is_transient_tg_error(e):
                    raise
            log.debug("Could not update transfer buttons %s/%s: %s", chat_id, msg_id, e)

    async def _render_transfer_card_media(self, msg: dict) -> Media | None:
        """Render a WeChat-style transfer PNG card when `link_card_images` is enabled, else None."""
        if not self.cfg.bridge.link_card_images or not is_transfer_message(msg):
            return None
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        thread_id = str(msg.get("threadId") or "")
        status = str(summary.get("status") or "").strip()
        amount_text = str(summary.get("amountText") or "").strip()
        memo = _normalize_wx_text(summary.get("memo"))
        outgoing = msg.get("direction") == "outgoing"
        recipient_name = ""
        if summary.get("isGroup") is True:
            recipient_id = str(summary.get("recipientId") or "").strip()
            if recipient_id:
                recipient_name = _normalize_wx_text(self._cached_display_name(thread_id, recipient_id))
        card_png = await asyncio.to_thread(
            cards.render_transfer_card,
            amount_text=amount_text,
            status=status,
            outgoing=outgoing,
            memo=memo,
            recipient_name=recipient_name,
        )
        self._schedule_card_cache_clear()
        if not card_png:
            return None
        return Media(card_png, "image/png", "transfer-card.png")

    async def _send_outgoing_transfer_card_as_user(
        self,
        chat_id: int,
        thread: dict,
        prefix: str,
        msg: dict,
        media: Media,
        reply_to: int | None,
        silent: bool,
    ) -> tuple[bool, list]:
        """Post an outgoing WeChat transfer card right-aligned via `self.user` (no buttons needed)."""
        user_client = getattr(self, "user", None)
        if (
            self.bot_only
            or user_client is None
            or not hasattr(user_client, "send_file")
            or not isinstance(media, Media)
            or media.filename != "transfer-card.png"
        ):
            return False, []
        top = self._topic_for(chat_id, thread["id"])
        reply = reply_to if reply_to is not None else top
        cap_html = prefix.rstrip("\n")
        try:
            sent = await self._send_as_user_guarded(
                chat_id,
                lambda f=media.tg_file(): user_client.send_file(
                    chat_id, f, caption=cap_html or None, parse_mode="html",
                    reply_to=reply, silent=silent, force_document=False,
                ),
                has_media=True,
                html_text=cap_html,
            )
            return True, ([sent] if sent is not None else [])
        except Exception as e:
            log.debug("Could not send outgoing transfer card via user client (%s); falling back to bot", e)
            return False, []

    async def _sync_bridged_transfer_msg(
        self,
        mid: str,
        msg: dict | None,
        *,
        action: str = "",
        res: dict | None = None,
        chat_id: int | None = None,
        msg_id: int | None = None,
        raise_transient: bool = False,
    ) -> None:
        """Refresh a bridged Telegram transfer message (card photo or text) and buttons in place."""
        if msg is None:
            try:
                msg = await self.wx.message(mid)
            except WeChatError:
                msg = None
        if msg is None:
            if chat_id is not None and msg_id is not None:
                await self._edit_transfer_msg_buttons(
                    chat_id, msg_id, None, raise_transient=raise_transient,
                )
            return

        updated_msg = dict(msg)
        summary = dict(msg.get("summary") or {}) if isinstance(msg.get("summary"), dict) else {}
        if res is not None and action:
            if new_status := _resolved_transfer_status(action, res):
                summary["status"] = new_status
                updated_msg["summary"] = summary

        thread_id = str(updated_msg.get("threadId") or "")
        server_id = updated_msg.get("serverId")
        targets, _ = _resolve_bridged_pay_targets(
            self, thread_id, mid, server_id, chat_id=chat_id, msg_id=msg_id,
        )
        if not targets:
            return

        try:
            thread = await self.wx.thread(thread_id) if thread_id else {"id": "", "kind": "direct"}
        except WeChatError:
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        header = await self._msg_header(thread, updated_msg)
        await self._warm_summary_names(updated_msg)
        buttons = await self._transfer_buttons(updated_msg)
        card_media = await self._render_transfer_card_media(updated_msg)
        try:
            for target_chat, msg_ids, side in targets:
                _, prefix = await self._resolve_quote(target_chat, updated_msg)
                if side == "user":
                    user_client = getattr(self, "user", None)
                    if (
                        not self.bot_only
                        and user_client is not None
                        and hasattr(user_client, "edit_message")
                        and card_media is not None
                        and msg_ids
                    ):
                        u_cap = prefix.rstrip("\n")
                        try:
                            await user_client.edit_message(
                                target_chat,
                                msg_ids[0],
                                u_cap or None,
                                file=card_media.tg_file(),
                                parse_mode="html",
                                link_preview=False,
                            )
                        except errors.MessageNotModifiedError:
                            pass
                        except Exception as e:
                            if raise_transient:
                                from .outbox import is_transient_tg_error
                                if is_transient_tg_error(e):
                                    raise
                            log.debug("Could not edit user-sent transfer card %s/%s: %s", target_chat, msg_ids[0], e)
                    continue

                if card_media is not None and msg_ids:
                    raw_cap = (header + prefix).rstrip("\n")
                    cap_text = _chunks(raw_cap, TG_CAPTION_LIMIT)[0] if raw_cap else ""
                    target_mid = msg_ids[0]
                    is_single = len(msg_ids) == 1
                    try:
                        edited = await self.bot.edit_message(
                            target_chat,
                            target_mid,
                            cap_text or None,
                            file=card_media.tg_file(),
                            parse_mode="html",
                            buttons=buttons if is_single else None,
                        )
                        if not is_single:
                            await self._edit_transfer_msg_buttons(
                                target_chat, msg_ids[-1], buttons, raise_transient=raise_transient,
                            )
                        if edited is not None and hasattr(self, "_index_tg_fwd_msg"):
                            self._index_tg_fwd_msg(
                                target_chat, "bot", edited, thread_id,
                                updated_msg["id"], server_id, sender_kind="bot",
                            )
                        continue
                    except errors.MessageNotModifiedError:
                        await self._edit_transfer_msg_buttons(
                            target_chat, msg_ids[-1], buttons, raise_transient=raise_transient,
                        )
                        continue
                    except Exception as e:
                        if raise_transient:
                            from .outbox import is_transient_tg_error
                            if is_transient_tg_error(e):
                                raise
                        log.debug(
                            "Could not edit transfer card media %s/%s (%s); falling back to text edit",
                            target_chat, target_mid, e,
                        )

                parts = _chunks(header + prefix + self._body(updated_msg))
                for idx, (tid_msg, part) in enumerate(zip(msg_ids, parts, strict=False)):
                    is_last = idx == min(len(msg_ids), len(parts)) - 1 and len(parts) <= len(msg_ids)
                    kw: dict = {"parse_mode": "html", "link_preview": False}
                    if is_last:
                        kw["buttons"] = buttons
                    try:
                        edited = await self.bot.edit_message(target_chat, tid_msg, part, **kw)
                        if edited is not None and hasattr(self, "_index_tg_fwd_msg"):
                            self._index_tg_fwd_msg(
                                target_chat, "bot", edited, thread_id,
                                updated_msg["id"], server_id, sender_kind="bot",
                            )
                    except errors.MessageNotModifiedError:
                        if is_last:
                            await self._edit_transfer_msg_buttons(
                                target_chat, tid_msg, buttons, raise_transient=raise_transient,
                            )
                    except Exception as e:
                        if raise_transient:
                            from .outbox import is_transient_tg_error
                            if is_transient_tg_error(e):
                                raise
                        log.debug("Could not refresh bridged transfer message %s/%s: %s", target_chat, tid_msg, e)
                        if is_last:
                            await self._edit_transfer_msg_buttons(
                                target_chat, tid_msg, buttons, raise_transient=raise_transient,
                            )
        finally:
            if card_media is not None:
                card_media.close()

    async def _resolve_transfer_peer_labels(self, item: dict) -> tuple[str, str]:
        """Return `(peer_or_sender_name, group_name)` for a `NativeTransfer` item."""
        msg = item.get("message") if isinstance(item.get("message"), dict) else {}
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        direction = str(item.get("direction") or "")
        thread_id = str(msg.get("threadId") or "")
        is_group = (summary.get("isGroup") is True) or is_group_id(thread_id)

        async def _contact_label(uid: str) -> str:
            uid = (uid or "").strip()
            if not uid:
                return ""
            if uid == self._self_wxid:
                return "我"
            remark, nick = await self._contact_names(uid)
            return remark or nick or uid

        async def _thread_label(tid: str) -> str:
            tid = (tid or "").strip()
            if not tid:
                return ""
            if title := self._link_title(tid):
                return title[2:].strip() if title.startswith("👥 ") else title
            try:
                th = await self.wx.thread(tid)
                if name := str(th.get("displayName") or "").strip():
                    return name
            except WeChatError:
                pass
            if not is_group_id(tid):
                return await _contact_label(tid)
            return tid

        if is_group:
            group_name = await _thread_label(thread_id)
            if direction == "sent":
                recip = str(summary.get("recipientId") or "").strip()
                who = await _contact_label(recip) if recip else ""
            else:
                sender = str(msg.get("senderId") or summary.get("payerId") or "").strip()
                if msg.get("senderId") and thread_id:
                    who = await self._sender_name(msg)
                else:
                    who = await _contact_label(sender)
            return who or group_name or "群成员", group_name

        peer_id = (
            str(summary.get("recipientId") or "").strip()
            if direction == "sent"
            else str(msg.get("senderId") or summary.get("payerId") or "").strip()
        ) or thread_id
        who = await _contact_label(peer_id)
        if who == peer_id and thread_id:
            who = await _thread_label(thread_id)
        return who or thread_id or "未知会话", ""

    # --- /transfers command (private chat & bridged chat) ---------------------------
    async def _build_transfers_view(
        self,
        *,
        direction: str | None = None,
        scope_thread: str = "",
        page: int = 0,
        note: str = "",
    ) -> tuple[str, list | None]:
        items = await self.wx.pending_transfers(direction=direction)
        if scope_thread:
            items = [
                it for it in items
                if isinstance(it.get("message"), dict) and str(it["message"].get("threadId") or "") == scope_thread
            ]

        received = [it for it in items if it.get("direction") == "received"]
        sent = [it for it in items if it.get("direction") == "sent"]

        def _list_tok(p: int = 0, d: str | None = direction, st: str = scope_thread) -> bytes:
            return self._make_ui_token({
                "action": "tx_list", "dir": d or "", "scope": st, "page": p,
            })

        if not received and not sent:
            if scope_thread:
                empty = "✅ 当前会话没有待处理的微信转账。"
                hint = "\n\n💡 发送 <code>/transfers all</code> 或私聊机器人发 <code>/transfers</code> 查看全部会话。"
            elif direction == "received":
                empty = "✅ 当前没有待我收款的微信转账。"
                hint = ""
            elif direction == "sent":
                empty = "✅ 当前没有等待对方收款的微信转账。"
                hint = ""
            else:
                empty = "✅ 当前没有待处理的微信转账。"
                hint = ""
            lines = [empty]
            if note:
                lines += ["", note]
            buttons: list = [[Button.inline("🔄 刷新", _list_tok(0))]]
            if scope_thread:
                buttons[0].append(Button.inline("📋 查看全部会话", _list_tok(0, None, "")))
            elif direction:
                buttons[0].append(Button.inline("📋 查看全部", _list_tok(0, None, "")))
            return "\n".join(lines) + hint, buttons

        # Exactly one received pending transfer (and no sent ones) -> jump straight to its detail card.
        if len(received) == 1 and not sent and direction != "sent":
            return await self._render_transfer_card(
                received[0], scope_thread=scope_thread, direction=direction, show_back=False, note=note,
            )

        scope_tag = ""
        if scope_thread:
            sname = self._link_title(scope_thread) or scope_thread
            scope_tag = f" · {_esc(sname)}"
        dir_tag = "（待我收款）" if direction == "received" else "（待对方收款）" if direction == "sent" else ""
        lines = [f"💸 <b>待处理的微信转账{dir_tag}{scope_tag}</b>（共 {len(items)} 笔）"]
        buttons = []

        slice_recv: list[dict] = []
        pages = 1
        start = 0
        if received:
            pages = max(1, (len(received) + TRANSFERS_PAGE_SIZE - 1) // TRANSFERS_PAGE_SIZE)
            page = max(0, min(page, pages - 1))
            start = page * TRANSFERS_PAGE_SIZE
            slice_recv = received[start:start + TRANSFERS_PAGE_SIZE]
        slice_sent = sent[:10] if sent else []

        visible_items = [*slice_recv, *slice_sent]
        peer_labels: list[tuple[str, str]] = []
        if visible_items:
            sem = asyncio.Semaphore(4)

            async def _resolve_one(item: dict) -> tuple[str, str]:
                async with sem:
                    return await self._resolve_transfer_peer_labels(item)

            peer_labels = list(await asyncio.gather(*(_resolve_one(it) for it in visible_items)))
        recv_labels = peer_labels[:len(slice_recv)]
        sent_labels = peer_labels[len(slice_recv):]

        if received:
            lines += ["", f"<b>📥 待我收款（{len(received)} 笔）</b>"]
            for offset, (it, (who, group_name)) in enumerate(zip(slice_recv, recv_labels, strict=True), start + 1):
                msg = it.get("message") or {}
                summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
                mid = str(msg.get("id") or "")
                amount = str(summary.get("amountText") or "转账").strip()
                memo = str(summary.get("memo") or "").strip()
                delayed = " · 延迟到账" if summary.get("status") == "pending_delayed" else ""
                who_text = f"{who}（{group_name}）" if (group_name and who != group_name) else who
                exp = _format_transfer_expiry(it.get("expiresAt"))
                row = f"{offset}. <b>{_esc(amount)}</b> · {_esc(who_text)}{delayed}"
                if memo:
                    row += f" — 「{_fmt_wx_text(_short(memo, 24))}」"
                if exp:
                    row += f" · {exp}"
                lines.append(row)
                if mid:
                    btn_label = f"💰 {offset}. {amount} · {_short(who, 14)}"
                    buttons.append([Button.inline(btn_label, self._make_ui_token({
                        "action": "tx_view",
                        "mid": mid,
                        "dir": direction or "",
                        "scope": scope_thread,
                        "page": page,
                    }))])
            if pages > 1:
                nav = []
                if page > 0:
                    nav.append(Button.inline("⬅️ 上一页", _list_tok(page - 1)))
                nav.append(Button.inline(f"{page + 1}/{pages}", _list_tok(page)))
                if page + 1 < pages:
                    nav.append(Button.inline("下一页 ➡️", _list_tok(page + 1)))
                buttons.append(nav)

        if sent:
            lines += ["", f"<b>📤 等待对方收款（{len(sent)} 笔）</b>"]
            for it, (who, group_name) in zip(slice_sent, sent_labels, strict=True):
                msg = it.get("message") or {}
                summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
                amount = str(summary.get("amountText") or "转账").strip()
                memo = str(summary.get("memo") or "").strip()
                delayed = " · 延迟到账" if summary.get("status") == "pending_delayed" else ""
                who_text = f"{who}（{group_name}）" if (group_name and who != group_name) else who
                exp = _format_transfer_expiry(it.get("expiresAt"))
                row = f"• <b>{_esc(amount)}</b> → {_esc(who_text)}{delayed}"
                if memo:
                    row += f" — 「{_fmt_wx_text(_short(memo, 24))}」"
                if exp:
                    row += f" · {exp}"
                lines.append(row)
            if len(sent) > 10:
                lines.append(f"（仅显示最近 10 笔，共 {len(sent)} 笔）")

        if note:
            lines += ["", note]
        if received:
            lines += ["", "点下方按钮查看详情并确认收款或退还。"]

        ctrl = [Button.inline("🔄 刷新", _list_tok(page))]
        if scope_thread:
            ctrl.append(Button.inline("📋 全部会话", _list_tok(0, direction, "")))
        elif direction:
            ctrl.append(Button.inline("📋 全部", _list_tok(0, None, "")))
        buttons.append(ctrl)
        return "\n".join(lines), buttons

    async def _render_transfer_card(
        self,
        item: dict,
        *,
        scope_thread: str = "",
        direction: str | None = None,
        page: int = 0,
        confirm: str = "",
        show_back: bool = True,
        note: str = "",
    ) -> tuple[str, list | None]:
        msg = item.get("message") if isinstance(item.get("message"), dict) else {}
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        mid = str(msg.get("id") or "")
        thread_id = str(msg.get("threadId") or "")
        amount = str(summary.get("amountText") or "").strip()
        memo = str(summary.get("memo") or "").strip()
        status = str(summary.get("status") or "").strip()
        status_label = _transfer_status_label(status, outgoing=(item.get("direction") == "sent"))
        who, group_name = await self._resolve_transfer_peer_labels(item)
        exp = _format_transfer_expiry(item.get("expiresAt"))

        head = f"💸 <b>微信转账 · {_esc(amount)}</b>" if amount else "💸 <b>微信转账</b>"
        if status_label:
            head += f"（{status_label}）"
        lines = [head, ""]
        if item.get("direction") == "sent":
            lines.append(f"收款人：{_esc(who)}")
        else:
            lines.append(f"来自：{_esc(who)}")
        if group_name and group_name != who:
            lines.append(f"所在群：{_esc(group_name)}")
        if memo:
            lines.append(f"说明：{_fmt_wx_text(memo)}")
        if exp:
            lines.append(f"到期：{exp}")

        if confirm == "accept":
            lines += ["", "⚠️ <b>请确认是否立即收款</b>（此操作涉及真实资金）。"]
        elif confirm == "refuse":
            lines += ["", "⚠️ <b>请确认是否将这笔转账退还给对方</b>。"]
        if note:
            lines += ["", note]

        base = {"mid": mid, "dir": direction or "", "scope": scope_thread, "page": page}
        buttons: list = []
        if item.get("direction") == "received" and status in PENDING_TRANSFER_STATUSES and mid:
            if confirm == "accept":
                amt_s = f" {amount}" if amount else ""
                buttons.append([
                    Button.inline(f"✅ 确认收款{amt_s}", self._make_ui_token({"action": "tx_do", "op": "accept", **base})),
                    Button.inline("↩️ 取消", self._make_ui_token({"action": "tx_view", **base})),
                ])
            elif confirm == "refuse":
                amt_s = f" {amount}" if amount else ""
                buttons.append([
                    Button.inline(f"⚠️ 确认退还{amt_s}", self._make_ui_token({"action": "tx_do", "op": "refuse", **base})),
                    Button.inline("↩️ 取消", self._make_ui_token({"action": "tx_view", **base})),
                ])
            else:
                buttons.append([Button.inline("💰 收款", self._make_ui_token({"action": "tx_ask", "op": "accept", **base}))])
                buttons.append([Button.inline("↩️ 退还", self._make_ui_token({"action": "tx_ask", "op": "refuse", **base}))])

        nav: list = []
        if thread_id and not scope_thread and (jump := await self._chat_jump_url(thread_id)):
            nav.append(Button.url("💬 打开会话", jump))
        if show_back:
            nav.append(Button.inline("⬅️ 返回列表", self._make_ui_token({
                "action": "tx_list", "dir": direction or "", "scope": scope_thread, "page": page,
            })))
        else:
            nav.append(Button.inline("🔄 刷新", self._make_ui_token({
                "action": "tx_list", "dir": direction or "", "scope": scope_thread, "page": 0,
            })))
        if nav:
            buttons.append(nav)
        return "\n".join(lines), buttons

    async def _find_pending_transfer(self, mid: str) -> dict | None:
        """Locate one pending transfer item by its message ID, or synthesize a fallback from `wx.message`."""
        try:
            items = await self.wx.pending_transfers()
        except WeChatError:
            items = []
        for it in items:
            m = it.get("message")
            if isinstance(m, dict) and str(m.get("id") or "") == mid:
                return it
        try:
            msg = await self.wx.message(mid)
        except WeChatError:
            return None
        if not is_transfer_message(msg):
            return None
        direction = "sent" if msg.get("direction") == "outgoing" else "received"
        return {"direction": direction, "expiresAt": None, "message": msg}

    async def cmd_transfers(self, event, arg: str = "") -> None:
        """Private `/transfers [in|out]` command."""
        direction, _, invalid = _parse_transfer_args(arg, allow_all_scope=False)
        if invalid:
            await event.reply(
                "💸 <b>查看待处理的微信转账</b>\n\n"
                "用法：\n"
                "• <code>/transfers</code> — 查看全部待处理转账\n"
                "• <code>/transfers in</code> — 只看待我收款\n"
                "• <code>/transfers out</code> — 只看待对方收款",
                parse_mode="html",
            )
            return
        try:
            text, buttons = await self._build_transfers_view(direction=direction)
        except WeChatError as e:
            await event.reply(f"⚠️ 获取待处理转账失败：{_esc(_transfer_api_error(e))}", parse_mode="html")
            return
        await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)

    async def cmd_chat_transfers(
        self, chat_id: int, reply_to: int | None, thread_id: str, arg: str = "",
        *, cmd_msg_id: int | None = None,
    ) -> None:
        """`/transfers [in|out|all]` inside a bridged group or topic."""
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再查看转账。")
            return
        direction, all_scope, invalid = _parse_transfer_args(arg, allow_all_scope=True)
        if invalid:
            await say(
                "💸 <b>查看待处理的微信转账</b>\n\n"
                "用法：<code>/transfers</code>（当前会话）· <code>/transfers all</code>（全部会话）· "
                "<code>/transfers in</code> / <code>/transfers out</code>",
            )
            return
        scope = "" if all_scope else thread_id
        try:
            text, buttons = await self._build_transfers_view(direction=direction, scope_thread=scope)
        except WeChatError as e:
            await say(f"⚠️ 获取待处理转账失败：{_esc(_transfer_api_error(e))}")
            return
        await self._reply_and_cleanup_cmd(
            chat_id, thread_id, cmd_msg_id, text,
            parse_mode="html", buttons=buttons, link_preview=False,
            delay=self._panel_notice_ttl, label="/transfers reply",
        )

    # --- callback: persistent buttons on bridged transfer messages ------------------
    async def _on_transfer_msg_callback(self, event, action: str, raw_mid: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        chat_id = event.chat_id
        msg_id = _cb_msg_id(event)
        if chat_id is None or msg_id is None:
            await event.answer("无法定位该转账消息", alert=True)
            return

        mid = (raw_mid or "").strip()
        thread_id = ""
        wx_msg: dict | None = None
        entry = (
            self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
            or self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
        )
        if entry:
            thread_id = entry[0] or ""
            if not mid and entry[1]:
                mid = entry[1]
            if not mid and entry[2]:
                wx_msg = await self._lookup_wx_message(thread_id, entry[1], entry[2])
                if wx_msg:
                    mid = str(wx_msg.get("id") or "").strip()
        if not mid:
            await event.answer("找不到该转账对应的微信消息记录", alert=True)
            return
        if mid in self._transfer_busy:
            await event.answer("该转账正在处理中，请稍候…")
            return

        if wx_msg is None:
            try:
                wx_msg = await self.wx.message(mid)
            except WeChatError as e:
                await event.answer(_transfer_api_error(e)[:180], alert=True)
                return

        summary = wx_msg.get("summary") if isinstance(wx_msg.get("summary"), dict) else {}
        status = str(summary.get("status") or "").strip()
        if status and status not in PENDING_TRANSFER_STATUSES:
            label = _transfer_status_label(status, outgoing=(wx_msg.get("direction") == "outgoing"))
            await self._sync_bridged_transfer_msg(mid, wx_msg, chat_id=chat_id, msg_id=msg_id)
            await event.answer(f"该转账已处理（{label}）" if label else "该转账已处理")
            return

        amount = str(summary.get("amountText") or "").strip()
        amt_s = f" {amount}" if amount else ""
        if action == "accept":
            confirm_label = f"✅ 确认收款{amt_s}"
            prompt = "请再次点击确认收款（涉及真实资金）"
        else:
            confirm_label = f"⚠️ 确认退还{amt_s}"
            prompt = "请再次点击确认退还给对方"
        confirm_buttons = [[
            Button.inline(confirm_label, self._make_ui_token({
                "action": "tx_msg_do",
                "op": action,
                "mid": mid,
                "tid": thread_id or str(wx_msg.get("threadId") or ""),
                "chat_id": chat_id,
                "msg_id": msg_id,
            })),
            Button.inline("↩️ 取消", self._make_ui_token({
                "action": "tx_msg_cancel",
                "mid": mid,
                "chat_id": chat_id,
                "msg_id": msg_id,
            })),
        ]]
        await self._edit_transfer_msg_buttons(chat_id, msg_id, confirm_buttons)
        await event.answer(prompt)

    # --- callback: short-lived UI tokens (`tx_*`) -----------------------------------
    async def on_transfer_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = str(payload.get("action") or "")
        try:
            if action == "tx_list":
                await self._ui_tx_list(event, payload)
            elif action == "tx_view":
                await self._ui_tx_view(event, payload, confirm="")
            elif action == "tx_ask":
                await self._ui_tx_view(event, payload, confirm=str(payload.get("op") or ""))
            elif action == "tx_do":
                await self._ui_tx_do(event, payload)
            elif action == "tx_msg_cancel":
                await self._ui_tx_msg_cancel(event, payload)
            elif action == "tx_msg_do":
                await self._ui_tx_msg_do(event, payload)
            else:
                await event.answer()
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 转账操作失败：{_esc(_transfer_api_error(e))}")
            await event.answer("操作失败")
        except Exception as e:
            log.exception("Transfer UI action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 转账操作失败：{_esc(type(e).__name__)}")
            await event.answer("操作失败")

    async def _ui_tx_list(self, event, p: dict) -> None:
        await event.answer("正在刷新…")
        direction = (p.get("dir") or "") or None
        scope = str(p.get("scope") or "")
        page = int(p.get("page") or 0)
        text, buttons = await self._build_transfers_view(direction=direction, scope_thread=scope, page=page)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_tx_view(self, event, p: dict, *, confirm: str) -> None:
        await event.answer()
        mid = str(p.get("mid") or "")
        direction = (p.get("dir") or "") or None
        scope = str(p.get("scope") or "")
        page = int(p.get("page") or 0)
        item = await self._find_pending_transfer(mid)
        if item is None:
            text, buttons = await self._build_transfers_view(
                direction=direction, scope_thread=scope, page=page,
                note="ℹ️ 这笔转账已不在待处理列表中。",
            )
            await self._edit_ui_msg(event, text, buttons)
            return
        text, buttons = await self._render_transfer_card(
            item, scope_thread=scope, direction=direction, page=page, confirm=confirm, show_back=True,
        )
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_tx_do(self, event, p: dict) -> None:
        op = str(p.get("op") or "")
        mid = str(p.get("mid") or "")
        if op not in ("accept", "refuse") or not mid:
            await event.answer("无效操作", alert=True)
            return
        if mid in self._transfer_busy:
            await event.answer("该转账正在处理中，请稍候…")
            return
        direction = (p.get("dir") or "") or None
        scope = str(p.get("scope") or "")
        page = int(p.get("page") or 0)
        act_label = "收款" if op == "accept" else "退还"

        self._transfer_busy.add(mid)
        await event.answer(f"正在{act_label}…")
        try:
            res = await (self.wx.accept_transfer(mid) if op == "accept" else self.wx.refuse_transfer(mid))
        except WeChatError as e:
            err_note = f"⚠️ {act_label}失败：{_esc(_transfer_api_error(e))}"
            item = await self._find_pending_transfer(mid)
            if item is not None:
                text, buttons = await self._render_transfer_card(
                    item, scope_thread=scope, direction=direction, page=page, note=err_note, show_back=True,
                )
            else:
                text, buttons = await self._build_transfers_view(
                    direction=direction, scope_thread=scope, page=page, note=err_note,
                )
            await self._edit_ui_msg(event, text, buttons)
            return
        finally:
            self._transfer_busy.discard(mid)

        settled_or_done, _toast, detail = _describe_transfer_result(op, res)
        item = await self._find_pending_transfer(mid)
        raw_msg = item.get("message") if isinstance(item, dict) else None
        if settled_or_done:
            await self._sync_bridged_transfer_msg(mid, raw_msg, action=op, res=res)
            if isinstance(item, dict) and isinstance(raw_msg, dict):
                updated_item = {
                    **item,
                    "message": {
                        **raw_msg,
                        "summary": {
                            **(raw_msg.get("summary") or {}),
                            **({"status": st} if (st := _resolved_transfer_status(op, res)) else {}),
                        },
                    },
                }
                text, buttons = await self._render_transfer_card(
                    updated_item, scope_thread=scope, direction=direction, page=page, note=detail, show_back=True,
                )
            else:
                text = detail
                buttons = [[Button.inline("⬅️ 返回列表", self._make_ui_token({
                    "action": "tx_list", "dir": direction or "", "scope": scope, "page": page,
                }))]]
            await self._edit_ui_msg(event, text, buttons)
            return

        # Refused or unknown -> keep card actionable with clear warning.
        if item is not None:
            text, buttons = await self._render_transfer_card(
                item, scope_thread=scope, direction=direction, page=page, note=detail, show_back=True,
            )
        else:
            text = detail
            buttons = [[Button.inline("⬅️ 返回列表", self._make_ui_token({
                "action": "tx_list", "dir": direction or "", "scope": scope, "page": page,
            }))]]
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_tx_msg_cancel(self, event, p: dict) -> None:
        chat_id = p.get("chat_id")
        msg_id = p.get("msg_id")
        mid = str(p.get("mid") or "")
        if isinstance(chat_id, int) and isinstance(msg_id, int) and mid:
            await self._edit_transfer_msg_buttons(chat_id, msg_id, _persistent_transfer_buttons(mid))
        await event.answer("已取消")

    async def _ui_tx_msg_do(self, event, p: dict) -> None:
        op = str(p.get("op") or "")
        mid = str(p.get("mid") or "")
        chat_id = p.get("chat_id")
        msg_id = p.get("msg_id")
        if op not in ("accept", "refuse") or not mid or not isinstance(chat_id, int) or not isinstance(msg_id, int):
            await event.answer("无效操作", alert=True)
            return
        if mid in self._transfer_busy:
            await event.answer("该转账正在处理中，请稍候…")
            return
        act_label = "收款" if op == "accept" else "退还"
        self._transfer_busy.add(mid)
        await self._edit_transfer_msg_buttons(chat_id, msg_id, [[Button.inline("⏳ 处理中…", b"txnoop:busy")]])
        try:
            res = await (self.wx.accept_transfer(mid) if op == "accept" else self.wx.refuse_transfer(mid))
        except WeChatError as e:
            if e.code == "transfer_target_unavailable":
                try:
                    fresh = await self.wx.message(mid)
                except WeChatError:
                    fresh = None
                fsum = fresh.get("summary") if isinstance(fresh, dict) and isinstance(fresh.get("summary"), dict) else {}
                fstatus = str(fsum.get("status") or "").strip()
                if fresh is not None and fstatus and fstatus not in PENDING_TRANSFER_STATUSES:
                    await self._sync_bridged_transfer_msg(mid, fresh, chat_id=chat_id, msg_id=msg_id)
                    label = _transfer_status_label(fstatus, outgoing=(fresh.get("direction") == "outgoing"))
                    await event.answer(f"该转账已处理（{label}）" if label else "该转账已处理")
                    return
            await self._edit_transfer_msg_buttons(chat_id, msg_id, _persistent_transfer_buttons(mid))
            await self.bot.send_message(
                chat_id, f"⚠️ {act_label}失败：{_esc(_transfer_api_error(e))}",
                parse_mode="html", reply_to=msg_id, link_preview=False,
            )
            await event.answer("操作失败")
            return
        except Exception as e:
            log.exception("Transfer %s failed for %s", op, mid)
            await self._edit_transfer_msg_buttons(chat_id, msg_id, _persistent_transfer_buttons(mid))
            await self.bot.send_message(
                chat_id, f"⚠️ {act_label}失败：{_esc(type(e).__name__)}",
                parse_mode="html", reply_to=msg_id, link_preview=False,
            )
            await event.answer("操作失败")
            return
        finally:
            self._transfer_busy.discard(mid)

        settled_or_done, toast, detail = _describe_transfer_result(op, res)
        if settled_or_done:
            await self._sync_bridged_transfer_msg(mid, None, action=op, res=res, chat_id=chat_id, msg_id=msg_id)
            await event.answer(toast)
            return

        await self._edit_transfer_msg_buttons(chat_id, msg_id, _persistent_transfer_buttons(mid))
        await self.bot.send_message(
            chat_id, detail, parse_mode="html", reply_to=msg_id, link_preview=False,
        )
        await event.answer(toast)
