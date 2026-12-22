"""Ordinary WeChat Red Packet (`49/2001`, `sceneid=1002`) inspection and one-click opening (agent-wechat >= 4.7.0).

Supports a hybrid dual-surface flow:
1. One-click `[🧧 拆红包]` inline callback directly on actionable incoming/group red-packet messages
   (persistent 16-char `rpid` stored in SQLite survives container restarts even when WeChat `messageId`
   exceeds Telegram's 64-byte callback / 64-char `startapp` limits).
2. `[📋 查看详情]` / `[🧧 查看红包详情]` opens the crimson-and-gold Telegram Mini App when `WEB_APP_URL`
   is configured, or falls back seamlessly to pure-Bot inline cover/detail/paginated reply cards.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime

import httpx
from telethon import Button, errors
from telethon.extensions import html as tg_html
from telethon.tl import functions, types

from . import cards
from .formatting import (
    MEDIA_REASONS,
    TG_CAPTION_LIMIT,
    _RED_PACKET_STATUS_LABELS,
    _chunks,
    _esc,
    _fmt_wx_text,
    _normalize_wx_text,
)
from .wechat import (
    _CHINA_TZ,
    Media,
    WeChatError,
    is_group_id,
    is_ordinary_red_packet,
    is_red_packet_message,
)

log = logging.getLogger("red_packets")

SETTLED_RED_PACKET_STATUSES = frozenset({"opened", "all_opened", "expired"})
PRE_SEND_5XX_CODES = frozenset({
    "red_packet_status_unavailable",
    "service_stopping",
    "media_disconnected",
    "auth_required",
})
_POST_SEND_TRANSPORT_ERRORS = (
    httpx.TimeoutException,
    httpx.ReadError,
    httpx.RemoteProtocolError,
)

_COMMON_PAY_ERRORS = {
    "real_name_required": (
        "当前微信账号未完成微信支付实名认证，请在手机微信「我 → 服务 → 钱包 → 身份信息」完成认证后再试"
    ),
    "auth_required": "微信尚未登录，请先完成登录再试",
    "account_identity_mismatch": "微信账号状态异常，请重新确认登录后再试",
    "mutation_in_progress": "当前已有另一笔操作正在处理中，请稍候再试",
    "service_stopping": "agent-wechat 服务正在停止或重启，请稍后再试",
    "session_superseded": "微信登录会话已更新，请稍后再试",
    "push_session_superseded": "微信连接状态已更新，请稍后再试",
    "authorization_generation_changed": "微信登录状态已变更，请重试",
}

RED_PACKET_ERRORS = {
    **_COMMON_PAY_ERRORS,
    "forbidden": "daemon 令牌没有 admin 权限，无法拆开红包（请给桥接用的令牌加上 admin 范围）",
    "insufficient_scope": "daemon 令牌没有 admin 权限，无法拆开红包（请给桥接用的令牌加上 admin 范围）",
    "red_packet_status_unavailable": "暂时无法向微信查询红包状态，未执行拆红包操作，请稍后重试",
    "red_packet_target_unavailable": "该消息不是当前可处理的普通微信红包（可能缺少元数据或已失效）",
    "operation_in_progress": "当前已有另一笔红包或资金操作正在处理中，请稍候再试",
    "media_disconnected": "微信连接暂时中断，请稍后重试",
    "invalid_request": "请求参数无效，请重新打开后再试",
    "not_found": "找不到该红包记录（可能尚未同步）",
}

_KIND_BADGES = {
    "lucky_draw": "拼手气",
    "exclusive": "专属",
}

_SETTLED_HINTS = {
    "opened": "你已领取过该红包",
    "all_opened": "手慢了，红包派完了",
    "expired": "该红包已超过 24 小时过期",
}


def _resolve_bridged_pay_targets(
    bridge,
    thread_id: str,
    mid: str,
    server_id,
    *,
    chat_id: int | None = None,
    msg_id: int | None = None,
) -> tuple[list[tuple[int, list[int], str]], tuple | None]:
    """Collect mapped Telegram targets `(chat_id, msg_ids, side)` for a bridged WeChat Pay message."""
    targets: list[tuple[int, list[int], str]] = []
    dest = bridge._dest_for_thread(thread_id) if thread_id else None
    if thread_id:
        if hit := bridge.store.tg_msgs_for_wx(
            thread_id, mid, server_id, side="bot", tg_chat=dest[0] if dest else None,
        ):
            # In supergroups (`chat < -1000000000000`), `tg_msgs_for_wx(side="bot")` also falls back to `side="user"`;
            # detect whether the row is actually user-only so we don't mistakenly try bot.edit_message on it.
            actual_side = "bot"
            if (
                hit[0] < -1000000000000
                and hit[1]
                and bridge.store.wx_entry_for_tg(hit[0], hit[1][0], side="bot") is None
                and bridge.store.wx_entry_for_tg(hit[0], hit[1][0], side="user") is not None
            ):
                actual_side = "user"
            targets.append((hit[0], hit[1], actual_side))
        elif hit_u := bridge.store.tg_msgs_for_wx(
            thread_id, mid, server_id, side="user", tg_chat=dest[0] if dest else None,
        ):
            targets.append((hit_u[0], hit_u[1], "user"))
    if not targets and chat_id is not None and msg_id is not None:
        targets.append((chat_id, [msg_id], "bot"))
    return targets, dest


def _cb_msg_id(event) -> int | None:
    mid = (
        getattr(event, "message_id", None)
        or getattr(event, "msg_id", None)
        or getattr(getattr(event, "original_update", None), "msg_id", None)
    )
    return mid if isinstance(mid, int) else None


def _cb_inline_msg_id(event):
    """Return `InputBotInlineMessageID` / `InputBotInlineMessageID64` from an inline callback query, else None."""
    for cand in (
        getattr(event, "msg_id", None),
        getattr(getattr(event, "original_update", None), "msg_id", None),
    ):
        if isinstance(cand, (types.InputBotInlineMessageID, types.InputBotInlineMessageID64)):
            return cand
    return None


def serialize_inline_msg_id(msg_id) -> str:
    """Serialize a Telethon `InputBotInlineMessageID[64]` to compact JSON, or '' if unsupported."""
    if isinstance(msg_id, types.InputBotInlineMessageID64):
        return json.dumps({
            "v": 64,
            "dc_id": int(msg_id.dc_id),
            "owner_id": int(msg_id.owner_id),
            "id": int(msg_id.id),
            "access_hash": int(msg_id.access_hash),
        }, separators=(",", ":"))
    if isinstance(msg_id, types.InputBotInlineMessageID):
        return json.dumps({
            "v": 32,
            "dc_id": int(msg_id.dc_id),
            "id": int(msg_id.id),
            "access_hash": int(msg_id.access_hash),
        }, separators=(",", ":"))
    return ""


def deserialize_inline_msg_id(raw: str | None):
    """Deserialize JSON produced by `serialize_inline_msg_id` back to `InputBotInlineMessageID[64]`."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    try:
        ver = int(obj.get("v") or 0)
        if ver == 64:
            return types.InputBotInlineMessageID64(
                dc_id=int(obj["dc_id"]),
                owner_id=int(obj["owner_id"]),
                id=int(obj["id"]),
                access_hash=int(obj["access_hash"]),
            )
        if ver == 32:
            return types.InputBotInlineMessageID(
                dc_id=int(obj["dc_id"]),
                id=int(obj["id"]),
                access_hash=int(obj["access_hash"]),
            )
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _build_inline_reply_markup(bot, buttons):
    if buttons is None:
        return None
    builder = getattr(bot, "build_reply_markup", None)
    return builder(buttons) if callable(builder) else buttons


def is_pre_send_open_error(err: BaseException) -> bool:
    """True only when `POST /red-packet/open` definitively failed BEFORE `openwxhb` was handed to WeChat."""
    if not isinstance(err, WeChatError):
        return False
    if 400 <= err.status < 500:
        return True
    return err.code in PRE_SEND_5XX_CODES


def red_packet_api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in RED_PACKET_ERRORS:
        return RED_PACKET_ERRORS["forbidden"]
    if e.status == 404 and e.code not in RED_PACKET_ERRORS:
        return RED_PACKET_ERRORS["not_found"]
    return RED_PACKET_ERRORS.get(e.code) or MEDIA_REASONS.get(e.code) or e.code


def format_cents(cents: int | None) -> str:
    """Format an integer amount in fen (1/100 yuan) as `¥X.XX` using integer arithmetic."""
    try:
        val = int(cents or 0)
    except (TypeError, ValueError):
        val = 0
    sign = "-" if val < 0 else ""
    yuan, fen = divmod(abs(val), 100)
    return f"{sign}¥{yuan}.{fen:02d}"


def format_claim_time(value: str | None, *, now: float | None = None) -> str:
    """Format WeChat's `receivedAtText`, converting pure-digit Unix epoch timestamps to China local time."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.isascii() and raw.isdigit():
        ts = int(raw)
        if ts > 10_000_000_000:
            ts //= 1000
        if ts <= 0:
            return ""
        cur = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(ts, tz=_CHINA_TZ)
        cur_dt = datetime.fromtimestamp(cur, tz=_CHINA_TZ)
        if dt.date() == cur_dt.date():
            return dt.strftime("%H:%M")
        return dt.strftime("%m-%d %H:%M")
    return raw


def describe_red_packet_refusal(
    refusal: str | None,
    error_message: str | None = None,
    retcode: int | str | None = None,
) -> tuple[str, str]:
    """Return `(short_toast, html_detail)` for a `refused` open outcome."""
    ref = str(refusal or "other").strip()
    wx_msg = str(error_message or "").strip()
    code_str = ""
    if retcode is not None and str(retcode).strip() not in ("", "0"):
        code_str = f"（错误码 {str(retcode).strip()}）"

    if ref == "real_name_required":
        detail = f"⚠️ {RED_PACKET_ERRORS['real_name_required']}"
        if wx_msg and wx_msg not in detail:
            detail += f"\n微信提示：{_esc(wx_msg)}"
        return "未完成微信支付实名认证", detail

    if ref == "intercepted":
        if wx_msg:
            return "微信支付风控拦截了领取", f"⚠️ 微信支付风控拦截了本次领取：{_esc(wx_msg)}{_esc(code_str)}"
        return "微信支付风控拦截了领取", f"⚠️ 微信支付风控拦截了本次领取{_esc(code_str)}，请前往手机微信查看。"

    if ref == "phone_required":
        if wx_msg:
            return "请在手机微信继续操作", f"⚠️ 微信要求在手机微信上继续操作：{_esc(wx_msg)}{_esc(code_str)}"
        return "请在手机微信继续操作", f"⚠️ 微信要求在手机微信上继续领取该红包{_esc(code_str)}。"

    if wx_msg:
        return "微信拒绝了拆红包", f"⚠️ 微信拒绝了拆红包：{_esc(wx_msg)}{_esc(code_str)}"
    return "微信拒绝了拆红包", f"⚠️ 微信拒绝了拆红包{_esc(code_str)}。"


def _detail_progress_line(detail: dict) -> str:
    head_title = str(detail.get("headTitle") or "").strip()
    if head_title:
        return head_title
    rec_cnt = detail.get("receivedCount")
    tot_cnt = detail.get("totalCount")
    tot_cents = detail.get("totalAmountCents")
    rec_cents = detail.get("receivedAmountCents")
    if isinstance(tot_cnt, int) and tot_cnt > 0:
        rec_i = int(rec_cnt) if isinstance(rec_cnt, int) else 0
        if isinstance(tot_cents, int) and tot_cents > 0:
            if isinstance(rec_cents, int) and rec_cents > 0 and rec_i < tot_cnt:
                return f"已领取 {rec_i}/{tot_cnt} 个，共 {format_cents(rec_cents)}/{format_cents(tot_cents)}"
            return f"已领取 {rec_i}/{tot_cnt} 个，共 {format_cents(tot_cents)}"
        return f"已领取 {rec_i}/{tot_cnt} 个"
    return ""


def _format_claim_records(records: list, *, start_index: int = 1, max_items: int = 20) -> list[str]:
    lines: list[str] = []
    for idx, rec in enumerate(records[:max_items], start_index):
        if not isinstance(rec, dict):
            continue
        name = str(rec.get("recipientName") or "微信用户").strip() or "微信用户"
        amt = format_cents(rec.get("amountCents"))
        tips = str(rec.get("gameTips") or "").strip()
        ts = format_claim_time(rec.get("receivedAtText"))
        ans = str(rec.get("answer") or "").strip()
        row = f"{idx}. {_fmt_wx_text(name)} · <b>{amt}</b>"
        if tips:
            row += f" 🏆 {_esc(tips)}"
        if ts:
            row += f"（{_esc(ts)}）"
        lines.append(row)
        if ans:
            lines.append(f"   <i>{_fmt_wx_text(ans)}</i>")
    return lines


def _resolved_red_packet_status(res: dict) -> str:
    st = str(res.get("redPacketStatus") or "").strip()
    if st in SETTLED_RED_PACKET_STATUSES:
        return st
    if str(res.get("outcome") or "").strip() == "done":
        return "opened"
    return ""


def reconcile_red_packet_uncertain(
    uncertain: set[str],
    mid: str,
    view: dict,
    *,
    from_cover_inspect: bool,
) -> tuple[bool, bool]:
    """Update `_red_packet_uncertain` from a `RedPacketView` and return `(cleared_uncertain, is_settled)`.

    Only clears `mid` from `uncertain` when WeChat confirms either a settled status
    (`opened` / `all_opened` / `expired`) or (on a cover `receivewxhb` inspect) `canOpen is True`.
    """
    status = str(view.get("redPacketStatus") or "").strip()
    is_settled = status in SETTLED_RED_PACKET_STATUSES
    confirmed_openable = from_cover_inspect and (view.get("canOpen") is True)
    if is_settled or confirmed_openable:
        was = mid in uncertain
        uncertain.discard(mid)
        return was, is_settled
    return False, False


def format_red_packet_open_reply(
    res: dict,
    *,
    detail_url: str | None = None,
    rpid: str = "",
    next_btn=None,
    show_records: bool = True,
) -> tuple[str, list | None]:
    """Render a compact Telegram HTML receipt reply for a `done` or `settled` `RedPacketOpenResult`."""
    outcome = str(res.get("outcome") or "").strip()
    detail = res.get("detail") if isinstance(res.get("detail"), dict) else None
    kind = str(res.get("kind") or "").strip()
    status = str(res.get("redPacketStatus") or "").strip()
    sender = str(res.get("senderName") or "").strip()
    sys_msg = str(res.get("systemMessage") or "").strip()
    status_msg = str(res.get("statusMessage") or "").strip()

    amt_cents = int(detail.get("amountCents") or 0) if detail else 0
    tot_cnt = int(detail.get("totalCount") or 0) if detail else 0
    records = detail.get("records") if (detail and isinstance(detail.get("records"), list)) else []
    is_group_rp = kind == "lucky_draw" or tot_cnt > 1

    lines: list[str] = []
    if outcome == "done":
        if amt_cents > 0:
            lines.append(f"🧧 <b>已拆开红包 · {format_cents(amt_cents)}</b>")
        else:
            lines.append("🧧 <b>已拆开红包</b>")
        if sys_msg:
            lines.append(f"<i>{_fmt_wx_text(sys_msg)}</i>")
        if detail and is_group_rp:
            if prog := _detail_progress_line(detail):
                lines.append(_esc(prog))
        if show_records and records:
            lines.append("")
            lines.extend(_format_claim_records(records, start_index=1))
    else:
        hint = _SETTLED_HINTS.get(status) or "该红包已无法领取"
        head = f"ℹ️ <b>{_esc(hint)}</b>"
        if sender:
            head += f"（{_fmt_wx_text(sender)}）"
        lines.append(head)
        if status_msg and status_msg != hint:
            lines.append(_fmt_wx_text(status_msg))
        if amt_cents > 0:
            lines.append(f"已领取金额：<b>{format_cents(amt_cents)}</b>")
        if detail and is_group_rp:
            if prog := _detail_progress_line(detail):
                lines.append(_esc(prog))

    buttons: list = []
    if detail_url:
        label = "📋 查看完整领取记录" if outcome == "done" else "🧧 查看红包详情"
        buttons.append([Button.url(label, detail_url)])
    elif outcome == "done" and next_btn is not None:
        buttons.append([next_btn])
    elif rpid and (outcome == "settled" or (outcome == "done" and detail is None)):
        buttons.append([Button.inline("📋 查看领取详情", f"rpv:{rpid}".encode("utf-8"))])
    return "\n".join(lines), (buttons or None)


def format_red_packet_view_card(
    view: dict,
    *,
    rpid: str = "",
    offset: int = 0,
    can_open_override: bool | None = None,
    detail_btn=None,
    next_btn=None,
    first_page_btn=None,
    refresh_btn=None,
) -> tuple[str, list | None]:
    """Render a `RedPacketView` (cover or receipt detail) into a pure-Bot HTML card."""
    kind = str(view.get("kind") or "").strip()
    status = str(view.get("redPacketStatus") or "").strip()
    sender = str(view.get("senderName") or "").strip()
    wishing = str(view.get("wishing") or "").strip()
    status_msg = str(view.get("statusMessage") or "").strip()
    extra_msg = str(view.get("extraMessage") or "").strip()
    can_open = bool(view.get("canOpen")) if can_open_override is None else can_open_override
    detail = view.get("detail") if isinstance(view.get("detail"), dict) else None

    badge = _KIND_BADGES.get(kind, "")
    title = f"{sender}的红包" if sender else "微信红包"
    if badge:
        title += f"（{badge}）"
    status_label = _RED_PACKET_STATUS_LABELS.get(status, "")
    head = f"🧧 <b>{_fmt_wx_text(title)}</b>"
    if status_label:
        head += f" · {status_label}"

    lines = [head]
    if wishing:
        lines.append(f"「{_fmt_wx_text(wishing)}」")

    if detail is not None:
        amt_cents = int(detail.get("amountCents") or 0)
        change_wording = str(detail.get("changeWording") or "").strip()
        records = detail.get("records") if isinstance(detail.get("records"), list) else []
        if amt_cents > 0:
            lines += ["", f"💰 我领到了 <b>{format_cents(amt_cents)}</b>"]
            if change_wording:
                lines.append(f"<i>{_esc(change_wording)}</i>")
        elif status_msg:
            lines += ["", _fmt_wx_text(status_msg)]
        if prog := _detail_progress_line(detail):
            lines += ["", f"<b>{_esc(prog)}</b>"]
        if records:
            lines.extend(_format_claim_records(records, start_index=max(0, int(offset)) + 1))
        else:
            lines.append("<i>暂无领取记录</i>")
    else:
        if status_msg:
            lines += ["", _fmt_wx_text(status_msg)]
        if extra_msg and extra_msg != status_msg:
            lines.append(_fmt_wx_text(extra_msg))
        if not status_msg and not extra_msg:
            if can_open:
                lines += ["", "红包尚未领取，点击下方按钮可直接拆开。"]
            else:
                if view.get("isSender"):
                    sender_hint = {
                        "opened": "红包已被领取" if kind == "lucky_draw" else "对方已领取",
                        "all_opened": "红包已被领完",
                        "expired": "该红包已超过 24 小时过期",
                    }.get(status, "当前无法拆开该红包。")
                    lines += ["", _esc(sender_hint)]
                else:
                    lines += ["", _esc(_SETTLED_HINTS.get(status) or "当前无法拆开该红包。")]

    buttons: list = []
    primary_row: list = []
    if can_open and rpid:
        primary_row.append(Button.inline("🧧 拆红包", f"rpo:{rpid}".encode("utf-8")))
    if detail_btn is not None:
        primary_row.append(detail_btn)
    if primary_row:
        buttons.append(primary_row)

    nav_row: list = []
    if first_page_btn is not None:
        nav_row.append(first_page_btn)
    if next_btn is not None:
        nav_row.append(next_btn)
    if refresh_btn is not None:
        nav_row.append(refresh_btn)
    if nav_row:
        buttons.append(nav_row)

    return "\n".join(lines), (buttons or None)


class RedPacketsMixin:
    """Ordinary WeChat red packet inspection and one-click opening. Mixed into Bridge."""

    def _red_packet_link_for_rpid(self, rpid: str) -> str | None:
        web_app = getattr(self, "web_app", None)
        if web_app is None or not rpid:
            return None
        link_fn = getattr(web_app, "red_packet_link", None)
        return link_fn(rpid) if callable(link_fn) else None

    def _is_openable_red_packet(self, msg: dict) -> bool:
        """True when `msg` is an ordinary unsettled red packet that this account may be able to open."""
        if not is_ordinary_red_packet(msg):
            return False
        if not str(msg.get("id") or "").strip():
            return False
        summary = msg.get("summary") or {}
        status = str(summary.get("status") or "").strip()
        if status in SETTLED_RED_PACKET_STATUSES:
            return False
        thread_id = str(msg.get("threadId") or "")
        is_group = is_group_id(thread_id)
        if msg.get("direction") == "outgoing" and not is_group:
            # Own 1:1 direct red packets cannot be opened by sender; own group lucky-draw packets CAN.
            return False
        recipient = str(summary.get("recipientId") or "").strip()
        if recipient and self._self_wxid and recipient != self._self_wxid:
            return False
        return True

    async def _red_packet_buttons(self, msg: dict) -> list | None:
        """Build hybrid inline/Mini App buttons for an ordinary red packet message, else None."""
        if not is_ordinary_red_packet(msg):
            return None
        mid = str(msg.get("id") or "").strip()
        if not mid:
            return None
        thread_id = str(msg.get("threadId") or "")
        if is_group_id(thread_id) and not self._self_wxid:
            await self._resolve_self_wxid()
        rpid = self.store.red_packet_id(mid, thread_id, msg.get("serverId"))
        url = self._red_packet_link_for_rpid(rpid)

        def detail_btn(label: str):
            return Button.url(label, url) if url else Button.inline(label, f"rpv:{rpid}".encode("utf-8"))

        if self._is_openable_red_packet(msg):
            if mid in self._red_packet_uncertain:
                return [
                    [Button.inline("🔄 刷新状态", f"rpr:{rpid}".encode("utf-8"))],
                    [detail_btn("📋 查看详情")],
                ]
            return [
                [Button.inline("🧧 拆红包", f"rpo:{rpid}".encode("utf-8"))],
                [detail_btn("📋 查看详情")],
            ]
        return [[detail_btn("🧧 查看红包详情")]]

    async def _edit_red_packet_msg_buttons(
        self,
        chat_id: int | None,
        msg_id: int | None,
        buttons,
        *,
        inline_msg_id=None,
        raise_transient: bool = False,
    ) -> None:
        if inline_msg_id is not None:
            await self._edit_inline_red_packet_msg(
                inline_msg_id, buttons=buttons, raise_transient=raise_transient,
            )
            return
        if chat_id is None or msg_id is None:
            return
        try:
            await self.bot.edit_message(chat_id, msg_id, None, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            if raise_transient:
                from .outbox import is_transient_tg_error
                if is_transient_tg_error(e):
                    raise
            log.debug("Could not update red-packet buttons %s/%s: %s", chat_id, msg_id, e)

    async def _edit_inline_red_packet_msg(
        self,
        inline_msg_id,
        *,
        card_media: Media | None = None,
        caption_html: str = "",
        buttons=None,
        chat_hint: int = 0,
        raise_transient: bool = False,
    ) -> bool:
        """Edit a right-aligned `via @bot` inline red-packet message (photo + buttons, or buttons only)."""
        bot = getattr(self, "bot", None)
        if bot is None or inline_msg_id is None:
            return False
        reply_markup = _build_inline_reply_markup(bot, buttons)
        media_tl = None
        if card_media is not None:
            upload_fn = getattr(self, "_upload_bot_inline_photo", None)
            if not callable(upload_fn):
                return False
            input_photo = await upload_fn(card_media.read(), chat_hint, file_name="red-packet-card.png")
            if input_photo is None:
                return False
            media_tl = types.InputMediaPhoto(id=input_photo)
        msg_text: str | None = None
        msg_entities = None
        if card_media is not None:
            plain, ents = tg_html.parse(caption_html or "")
            msg_text = plain or ""
            msg_entities = ents or None
        req = functions.messages.EditInlineBotMessageRequest(
            id=inline_msg_id,
            media=media_tl,
            message=msg_text,
            entities=msg_entities,
            reply_markup=reply_markup,
        )
        try:
            await bot(req)
            return True
        except errors.MessageNotModifiedError:
            if card_media is not None:
                try:
                    await bot(functions.messages.EditInlineBotMessageRequest(
                        id=inline_msg_id, reply_markup=reply_markup,
                    ))
                except errors.MessageNotModifiedError:
                    pass
                except Exception as e:
                    if raise_transient:
                        from .outbox import is_transient_tg_error
                        if is_transient_tg_error(e):
                            raise
                    log.debug("Could not refresh inline red-packet buttons: %s", e)
            return True
        except Exception as e:
            if raise_transient:
                from .outbox import is_transient_tg_error
                if is_transient_tg_error(e):
                    raise
            log.debug("Could not edit inline red-packet message: %s", e)
            return False

    async def _send_outgoing_red_packet_card_as_user(
        self,
        chat_id: int,
        thread: dict,
        prefix: str,
        msg: dict,
        media: Media,
        reply_to: int | None,
        silent: bool,
    ) -> tuple[bool, list]:
        """Try to post an outgoing WeChat red-packet card right-aligned via `self.user` (`via @bot` inline mode).

        Returns `(True, sent_msgs)` when Telegram accepted the user-side send, or `(False, [])` so callers fall back
        to the standard Bot send on the left.
        """
        user_client = getattr(self, "user", None)
        if (
            self.bot_only
            or user_client is None
            or not isinstance(media, Media)
            or media.filename != "red-packet-card.png"
        ):
            return False, []
        top = self._topic_for(chat_id, thread["id"])
        reply = reply_to if reply_to is not None else top
        cap_html = prefix.rstrip("\n")
        rp_buttons = await self._red_packet_buttons(msg) if is_ordinary_red_packet(msg) else None
        mid = str(msg.get("id") or "").strip()
        thread_id = str(msg.get("threadId") or thread.get("id") or "").strip()
        server_id = str(msg.get("serverId") or "").strip()

        if rp_buttons:
            inline_sent, first_inline = await self._send_user_inline_card(
                chat_id,
                card_png=media.read(),
                caption_html=cap_html,
                buttons=rp_buttons,
                title="微信红包",
                reply_to=reply,
                silent=silent,
                file_name="red-packet-card.png",
                red_packet_target=(mid, thread_id, server_id) if mid else None,
            )
            if inline_sent:
                return True, ([first_inline] if first_inline is not None else [])
            return False, []

        # Outgoing enterprise red packet (no buttons needed): direct user send places card cleanly on the right.
        if not hasattr(user_client, "send_file"):
            return False, []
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
            log.debug("Could not send outgoing red-packet card via user client (%s); falling back to bot", e)
            return False, []

    async def _resolve_red_packet_target(
        self,
        raw_rpid: str,
        chat_id: int | None,
        msg_id: int | None,
    ) -> tuple[str, str, str]:
        """Resolve `(wx_msg_id, thread_id, rpid)` from `store.red_packets` with `msgmap` fallback."""
        rpid = (raw_rpid or "").strip()
        mid = ""
        thread_id = ""
        server_id = ""
        if rpid:
            if rec := self.store.get_red_packet(rpid):
                mid = str(rec.get("wx_msg") or "").strip()
                thread_id = str(rec.get("wx_thread") or "").strip()
                server_id = str(rec.get("wx_server") or "").strip()
        if not mid and chat_id is not None and msg_id is not None:
            entry = (
                self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
                or self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
            )
            if entry:
                thread_id = entry[0] or thread_id
                if entry[1]:
                    mid = str(entry[1]).strip()
                if entry[2]:
                    server_id = str(entry[2]).strip()
                if not mid and entry[2]:
                    wx_msg = await self._lookup_wx_message(thread_id, entry[1], entry[2])
                    if wx_msg:
                        mid = str(wx_msg.get("id") or "").strip()
                        thread_id = str(wx_msg.get("threadId") or thread_id).strip()
                        server_id = str(wx_msg.get("serverId") or server_id).strip()
        if mid and (not rpid or not self.store.get_red_packet(rpid)):
            rpid = self.store.red_packet_id(mid, thread_id, server_id or None)
        return mid, thread_id, rpid

    async def _render_red_packet_card_media(self, msg: dict, *, amount_cents: int = 0) -> Media | None:
        """Render a WeChat-style red packet PNG card when `link_card_images` is enabled, else None."""
        if not self.cfg.bridge.link_card_images or not is_red_packet_message(msg):
            return None
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        thread_id = str(msg.get("threadId") or "")
        mid = str(msg.get("id") or "").strip()
        status = str(summary.get("status") or "").strip()
        scene = str(summary.get("scene") or "").strip()
        greeting = _normalize_wx_text(summary.get("greeting"))
        recipient_id = str(summary.get("recipientId") or "").strip()
        recipient_name = ""
        if recipient_id:
            recipient_name = _normalize_wx_text(self._cached_display_name(thread_id, recipient_id))
        eff_cents = int(amount_cents or 0)
        if status == "opened" and eff_cents <= 0 and mid:
            eff_cents = self.store.get_red_packet_claimed_cents(mid, thread_id, msg.get("serverId"))
        amount_text = format_cents(eff_cents) if (status == "opened" and eff_cents > 0) else ""
        card_png = await asyncio.to_thread(
            cards.render_red_packet_card,
            greeting=greeting,
            status=status,
            scene=scene,
            recipient_name=recipient_name,
            amount_text=amount_text,
        )
        self._schedule_card_cache_clear()
        if not card_png:
            return None
        return Media(card_png, "image/png", "red-packet-card.png")

    async def _sync_bridged_red_packet_msg(
        self,
        mid: str,
        msg: dict | None = None,
        *,
        red_packet_status: str = "",
        claimed_cents: int = 0,
        chat_id: int | None = None,
        msg_id: int | None = None,
        inline_msg_id=None,
        raise_transient: bool = False,
    ) -> bool:
        """Refresh a bridged Telegram red-packet message (inline right-aligned card, bot card photo, or text) in place.

        Returns True when updated in place as a rendered visual card photo, False when updated as plain text.
        """
        if red_packet_status in SETTLED_RED_PACKET_STATUSES:
            self._red_packet_uncertain.discard(mid)
        if msg is None:
            try:
                msg = await self.wx.message(mid)
            except (WeChatError, httpx.HTTPError):
                msg = None
        if msg is None:
            rpid = self.store.find_red_packet_id(mid, "") or ""
            rec = self.store.get_red_packet(rpid) if rpid else None
            if claimed_cents > 0:
                self.store.set_red_packet_claimed_cents(
                    mid, claimed_cents,
                    wx_thread=str((rec or {}).get("wx_thread") or ""),
                    wx_server=(rec or {}).get("wx_server") or None,
                )
            eff_inline = inline_msg_id or deserialize_inline_msg_id((rec or {}).get("inline_msg_json"))
            fallback_targets: list[tuple[int, list[int]]] = []
            if chat_id is not None and msg_id is not None:
                fallback_targets.append((chat_id, [msg_id]))
            elif rec:
                rec_thread = str(rec.get("wx_thread") or "")
                if rec_thread:
                    dest = self._dest_for_thread(rec_thread)
                    if hit := self.store.tg_msgs_for_wx(
                        rec_thread, mid, rec.get("wx_server") or None, tg_chat=dest[0] if dest else None,
                    ):
                        fallback_targets.append(hit)
            if eff_inline is not None or fallback_targets:
                url = self._red_packet_link_for_rpid(rpid) if rpid else None

                def _fb_det(label: str):
                    return Button.url(label, url) if url else Button.inline(label, f"rpv:{rpid}".encode())

                if red_packet_status in SETTLED_RED_PACKET_STATUSES and rpid:
                    fallback_btns = [[_fb_det("🧧 查看红包详情")]]
                elif mid in self._red_packet_uncertain and rpid:
                    fallback_btns = [
                        [Button.inline("🔄 刷新状态", f"rpr:{rpid}".encode())],
                        [_fb_det("📋 查看详情")],
                    ]
                elif rpid:
                    fallback_btns = [
                        [Button.inline("🧧 拆红包", f"rpo:{rpid}".encode())],
                        [_fb_det("📋 查看详情")],
                    ]
                else:
                    fallback_btns = None
                if eff_inline is not None:
                    await self._edit_red_packet_msg_buttons(
                        None, None, fallback_btns, inline_msg_id=eff_inline, raise_transient=raise_transient,
                    )
                else:
                    for target_chat, target_ids in fallback_targets:
                        if target_ids:
                            await self._edit_red_packet_msg_buttons(
                                target_chat, target_ids[-1], fallback_btns, raise_transient=raise_transient,
                            )
            return False

        updated_msg = dict(msg)
        summary = dict(msg.get("summary") or {}) if isinstance(msg.get("summary"), dict) else {}
        if red_packet_status in SETTLED_RED_PACKET_STATUSES:
            summary["status"] = red_packet_status
            updated_msg["summary"] = summary
        elif str(summary.get("status") or "").strip() in SETTLED_RED_PACKET_STATUSES:
            self._red_packet_uncertain.discard(mid)

        thread_id = str(updated_msg.get("threadId") or "")
        server_id = updated_msg.get("serverId")
        if claimed_cents > 0:
            self.store.set_red_packet_claimed_cents(
                mid, claimed_cents, wx_thread=thread_id, wx_server=server_id,
            )
        if inline_msg_id is not None:
            if ser := serialize_inline_msg_id(inline_msg_id):
                self.store.set_red_packet_inline_msg(mid, ser, wx_thread=thread_id, wx_server=server_id)
        eff_inline = inline_msg_id or deserialize_inline_msg_id(
            self.store.get_red_packet_inline_msg(mid, thread_id, server_id),
        )

        # Collect mapped targets: `(chat_id, msg_ids, side)` — distinguish user-sent right-aligned vs bot-sent.
        targets, dest = _resolve_bridged_pay_targets(
            self, thread_id, mid, server_id, chat_id=chat_id, msg_id=msg_id,
        )
        if not targets and eff_inline is None:
            return False

        try:
            thread = await self.wx.thread(thread_id) if thread_id else {"id": "", "kind": "direct"}
        except (WeChatError, httpx.HTTPError):
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        header = await self._msg_header(thread, updated_msg)
        await self._warm_summary_names(updated_msg)
        buttons = await self._red_packet_buttons(updated_msg)
        card_media = await self._render_red_packet_card_media(updated_msg, amount_cents=claimed_cents)
        updated_as_card = False
        try:
            # 1) Right-aligned `via @bot` inline red-packet card: edit photo + inline buttons in place!
            if eff_inline is not None and card_media is not None:
                chat_hint = targets[0][0] if targets else (dest[0] if dest else 0)
                prefix = ""
                if chat_hint:
                    _, prefix = await self._resolve_quote(chat_hint, updated_msg)
                inline_cap = prefix.rstrip("\n")
                if await self._edit_inline_red_packet_msg(
                    eff_inline,
                    card_media=card_media,
                    caption_html=inline_cap,
                    buttons=buttons,
                    chat_hint=chat_hint,
                    raise_transient=raise_transient,
                ):
                    return True

            for target_chat, msg_ids, side in targets:
                _, prefix = await self._resolve_quote(target_chat, updated_msg)
                if side == "user":
                    # User-sent outgoing card without `/setinlinefeedback` inline_msg_id:
                    # edit via `self.user.edit_message` so it stays on the right and visibly turns dark ochre,
                    # placing a clickable detail link in the caption (user messages cannot carry inline buttons).
                    user_client = getattr(self, "user", None)
                    if (
                        not self.bot_only
                        and user_client is not None
                        and hasattr(user_client, "edit_message")
                        and card_media is not None
                        and msg_ids
                    ):
                        rpid = self.store.find_red_packet_id(mid, thread_id, server_id) or ""
                        url = self._red_packet_link_for_rpid(rpid) if rpid else None
                        link_line = f'<a href="{_esc(url)}">🧧 查看红包详情</a>' if url else ""
                        u_cap = f"{prefix.rstrip(chr(10))}\n{link_line}".strip("\n") if link_line else prefix.rstrip("\n")
                        try:
                            await user_client.edit_message(
                                target_chat,
                                msg_ids[0],
                                u_cap or None,
                                file=card_media.tg_file(),
                                parse_mode="html",
                                link_preview=False,
                            )
                            updated_as_card = True
                        except errors.MessageNotModifiedError:
                            updated_as_card = True
                        except Exception as e:
                            if raise_transient:
                                from .outbox import is_transient_tg_error
                                if is_transient_tg_error(e):
                                    raise
                            log.debug("Could not edit user-sent red-packet card %s/%s: %s", target_chat, msg_ids[0], e)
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
                            await self._edit_red_packet_msg_buttons(
                                target_chat, msg_ids[-1], buttons, raise_transient=raise_transient,
                            )
                        if edited is not None and hasattr(self, "_index_tg_fwd_msg"):
                            self._index_tg_fwd_msg(
                                target_chat, "bot", edited, thread_id,
                                updated_msg["id"], updated_msg.get("serverId"), sender_kind="bot",
                            )
                        updated_as_card = True
                        continue
                    except errors.MessageNotModifiedError:
                        await self._edit_red_packet_msg_buttons(
                            target_chat, msg_ids[-1], buttons, raise_transient=raise_transient,
                        )
                        updated_as_card = True
                        continue
                    except Exception as e:
                        if raise_transient:
                            from .outbox import is_transient_tg_error
                            if is_transient_tg_error(e):
                                raise
                        # Legacy plain-text red-packet messages cannot be edited into photo media on Telegram;
                        # fall through to the plain-text editor below.
                        log.debug(
                            "Could not edit red-packet card media %s/%s (%s); falling back to text edit",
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
                                updated_msg["id"], updated_msg.get("serverId"), sender_kind="bot",
                            )
                    except errors.MessageNotModifiedError:
                        if is_last:
                            await self._edit_red_packet_msg_buttons(
                                target_chat, tid_msg, buttons, raise_transient=raise_transient,
                            )
                    except Exception as e:
                        if raise_transient:
                            from .outbox import is_transient_tg_error
                            if is_transient_tg_error(e):
                                raise
                        log.debug("Could not refresh bridged red-packet message %s/%s: %s", target_chat, tid_msg, e)
                        if is_last:
                            await self._edit_red_packet_msg_buttons(
                                target_chat, tid_msg, buttons, raise_transient=raise_transient,
                            )
        finally:
            if card_media is not None:
                card_media.close()
        return updated_as_card

    def _is_bridged_msg(self, mid: str, thread_id: str, chat_id: int, msg_id: int) -> bool:
        entry = (
            self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
            or self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
        )
        if not entry:
            return False
        if entry[1] and str(entry[1]).strip() == mid:
            return True
        if thread_id and entry[0] == thread_id:
            hit = self.store.tg_msgs_for_wx(thread_id, mid, None, tg_chat=chat_id)
            return bool(hit and msg_id in hit[1])
        return False

    async def _restore_clicked_buttons(
        self,
        mid: str,
        rpid: str,
        chat_id: int | None,
        msg_id: int | None,
        is_bridged: bool,
        *,
        inline_msg_id=None,
    ) -> None:
        if is_bridged:
            await self._sync_bridged_red_packet_msg(
                mid, None, chat_id=chat_id, msg_id=msg_id, inline_msg_id=inline_msg_id,
            )
            return
        url = self._red_packet_link_for_rpid(rpid)
        det_btn = Button.url("📋 查看详情", url) if url else Button.inline("📋 查看详情", f"rpv:{rpid}".encode("utf-8"))
        if mid in self._red_packet_uncertain:
            btns = [
                [Button.inline("🔄 刷新状态", f"rpr:{rpid}".encode("utf-8"))],
                [det_btn],
            ]
        else:
            btns = [
                [Button.inline("🧧 拆红包", f"rpo:{rpid}".encode("utf-8"))],
                [det_btn],
            ]
        await self._edit_red_packet_msg_buttons(chat_id, msg_id, btns, inline_msg_id=inline_msg_id)

    def _reply_dest_for_red_packet(
        self, chat_id: int | None, msg_id: int | None, thread_id: str,
    ) -> tuple[int | None, int | None]:
        """Return `(target_chat_id, reply_to_msg_id)` for follow-up bot notices (supporting inline callbacks)."""
        if chat_id is not None:
            return chat_id, msg_id
        if thread_id:
            if dest := self._dest_for_thread(thread_id):
                return dest[0], dest[1]
        return None, None

    # --- callback: persistent `rpo:<rpid>` one-click open -------------------------
    async def _on_red_packet_open_callback(self, event, raw_rpid: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        chat_id = event.chat_id
        msg_id = _cb_msg_id(event)
        inline_msg_id = _cb_inline_msg_id(event)
        if inline_msg_id is None and (chat_id is None or msg_id is None):
            await event.answer("无法定位该红包消息", alert=True)
            return

        mid, thread_id, rpid = await self._resolve_red_packet_target(raw_rpid, chat_id, msg_id)
        if not mid:
            await event.answer("找不到该红包对应的微信消息记录", alert=True)
            return
        if inline_msg_id is not None:
            if ser := serialize_inline_msg_id(inline_msg_id):
                self.store.set_red_packet_inline_msg(mid, ser, wx_thread=thread_id)
        if mid in self._red_packet_busy:
            await event.answer("该红包正在拆开中，请稍候…")
            return

        is_bridged = True if inline_msg_id is not None else self._is_bridged_msg(mid, thread_id, chat_id, msg_id)
        reply_chat, reply_to = self._reply_dest_for_red_packet(chat_id, msg_id, thread_id)
        if mid in self._red_packet_uncertain:
            await self._sync_bridged_red_packet_msg(
                mid, None,
                chat_id=chat_id if is_bridged else None,
                msg_id=msg_id if is_bridged else None,
                inline_msg_id=inline_msg_id,
            )
            if not is_bridged:
                await self._restore_clicked_buttons(mid, rpid, chat_id, msg_id, False, inline_msg_id=inline_msg_id)
            await event.answer("上次拆红包未收到回执，请先点击「刷新状态」核对后再试", alert=True)
            return

        res: dict | None = None
        outcome = "unknown"
        pre_send_err: WeChatError | None = None
        self._red_packet_busy.add(mid)
        try:
            await self._edit_red_packet_msg_buttons(
                chat_id, msg_id, [[Button.inline("⏳ 正在拆开…", b"rpnoop:busy")]], inline_msg_id=inline_msg_id,
            )
            try:
                res = await self.wx.open_red_packet(mid)
            except Exception as e:
                if is_pre_send_open_error(e):
                    if not isinstance(e, WeChatError):
                        raise RuntimeError(
                            f"Expected WeChatError for pre-send open failure, got {type(e).__name__}"
                        ) from e
                    pre_send_err = e
                elif isinstance(e, (*_POST_SEND_TRANSPORT_ERRORS, WeChatError, httpx.HTTPError)):
                    log.warning("Red packet open uncertain for %s (%s: %s); never retrying", mid, type(e).__name__, e)
                    res = {"messageId": mid, "outcome": "unknown", "sent": True}
                else:
                    log.exception("Red packet open failed unexpectedly for %s", mid)
                    res = {"messageId": mid, "outcome": "unknown", "sent": True}

            if pre_send_err is None:
                outcome = str((res or {}).get("outcome") or "unknown").strip()
                if outcome in ("done", "settled"):
                    self._red_packet_uncertain.discard(mid)
                elif outcome == "unknown":
                    self._red_packet_uncertain.add(mid)
        finally:
            self._red_packet_busy.discard(mid)

        if pre_send_err is not None:
            e = pre_send_err
            if e.code == "red_packet_target_unavailable":
                try:
                    fresh = await self.wx.message(mid)
                except (WeChatError, httpx.HTTPError):
                    fresh = None
                fsum = fresh.get("summary") if isinstance(fresh, dict) and isinstance(fresh.get("summary"), dict) else {}
                fstatus = str(fsum.get("status") or "").strip()
                if fresh is not None and fstatus in SETTLED_RED_PACKET_STATUSES:
                    self._red_packet_uncertain.discard(mid)
                    await self._sync_bridged_red_packet_msg(
                        mid, fresh, red_packet_status=fstatus,
                        chat_id=chat_id if is_bridged else None,
                        msg_id=msg_id if is_bridged else None,
                        inline_msg_id=inline_msg_id,
                    )
                    if not is_bridged:
                        await self._edit_red_packet_msg_buttons(chat_id, msg_id, None, inline_msg_id=inline_msg_id)
                    label = _RED_PACKET_STATUS_LABELS.get(fstatus, "已处理")
                    await event.answer(f"该红包{label}")
                    return
            await self._restore_clicked_buttons(mid, rpid, chat_id, msg_id, is_bridged, inline_msg_id=inline_msg_id)
            if reply_chat is not None:
                await self.bot.send_message(
                    reply_chat, f"⚠️ 拆红包失败：{_esc(red_packet_api_error(e))}",
                    parse_mode="html", reply_to=reply_to, link_preview=False,
                )
            await event.answer("拆红包失败")
            return

        if res is None:
            raise RuntimeError("Red packet open returned no result")
        if outcome in ("done", "settled"):
            resolved_status = _resolved_red_packet_status(res)
            detail = res.get("detail") if isinstance(res.get("detail"), dict) else None
            amt_cents = int(detail.get("amountCents") or 0) if detail else 0
            updated_as_card = await self._sync_bridged_red_packet_msg(
                mid, None, red_packet_status=resolved_status,
                claimed_cents=amt_cents if (resolved_status == "opened" and amt_cents > 0) else 0,
                chat_id=chat_id if is_bridged else None,
                msg_id=msg_id if is_bridged else None,
                inline_msg_id=inline_msg_id,
            )
            if not is_bridged:
                await self._edit_red_packet_msg_buttons(chat_id, msg_id, None, inline_msg_id=inline_msg_id)

            if not (is_bridged and updated_as_card) and reply_chat is not None:
                url = self._red_packet_link_for_rpid(rpid)
                next_btn = None
                if (
                    outcome == "done"
                    and not url
                    and detail
                    and detail.get("nextOffset") is not None
                    and detail.get("beforeTimestamp")
                ):
                    next_btn = Button.inline("下一页 ➡️", self._make_ui_token({
                        "action": "rp_more",
                        "mid": mid,
                        "rpid": rpid,
                        "offset": int(detail["nextOffset"]),
                        "before_ts": str(detail["beforeTimestamp"]),
                    }))
                reply_text, reply_btns = format_red_packet_open_reply(
                    res,
                    detail_url=url,
                    rpid=rpid,
                    next_btn=next_btn,
                    show_records=not bool(url),
                )
                await self.bot.send_message(
                    reply_chat, reply_text, parse_mode="html", reply_to=reply_to,
                    buttons=reply_btns, link_preview=False,
                )
            if outcome == "done":
                toast = f"🧧 领到了 {format_cents(amt_cents)}" if amt_cents > 0 else "🧧 已拆开红包"
            else:
                toast = _SETTLED_HINTS.get(resolved_status) or "该红包已处理"
            await event.answer(toast)
            return

        if outcome == "refused":
            await self._restore_clicked_buttons(mid, rpid, chat_id, msg_id, is_bridged, inline_msg_id=inline_msg_id)
            toast, html_detail = describe_red_packet_refusal(
                res.get("refusal"), res.get("errorMessage"), res.get("retcode"),
            )
            if reply_chat is not None:
                await self.bot.send_message(
                    reply_chat, html_detail, parse_mode="html", reply_to=reply_to, link_preview=False,
                )
            await event.answer(toast)
            return

        # `unknown` (lost reply or ambiguous post-send error): hide 拆红包 until refreshed!
        await self._sync_bridged_red_packet_msg(
            mid, None,
            chat_id=chat_id if is_bridged else None,
            msg_id=msg_id if is_bridged else None,
            inline_msg_id=inline_msg_id,
        )
        if not is_bridged:
            await self._restore_clicked_buttons(mid, rpid, chat_id, msg_id, False, inline_msg_id=inline_msg_id)
        if reply_chat is not None:
            await self.bot.send_message(
                reply_chat,
                "⚠️ 拆红包请求已发出，但未收到微信回执，当前无法确认是否已领取。"
                "请先在手机微信确认后再点击「刷新状态」（系统不会自动重复提交）。",
                parse_mode="html", reply_to=reply_to, link_preview=False,
            )
        await event.answer("未收到微信回执，请在手机确认")

    # --- callback: persistent `rpv:<rpid>` pure-Bot inspect -----------------------
    async def _on_red_packet_view_callback(self, event, raw_rpid: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        chat_id = event.chat_id
        msg_id = _cb_msg_id(event)
        inline_msg_id = _cb_inline_msg_id(event)
        if inline_msg_id is None and (chat_id is None or msg_id is None):
            await event.answer("无法定位该红包消息", alert=True)
            return

        mid, thread_id, rpid = await self._resolve_red_packet_target(raw_rpid, chat_id, msg_id)
        if not mid:
            await event.answer("找不到该红包对应的微信消息记录", alert=True)
            return
        if inline_msg_id is not None:
            if ser := serialize_inline_msg_id(inline_msg_id):
                self.store.set_red_packet_inline_msg(mid, ser, wx_thread=thread_id)
        reply_chat, reply_to = self._reply_dest_for_red_packet(chat_id, msg_id, thread_id)
        if reply_chat is None:
            await event.answer("无法定位该红包所在对话", alert=True)
            return
        await event.answer("正在获取红包信息…")
        try:
            view = await self.wx.red_packet(mid, detail=False)
        except WeChatError as e:
            await self.bot.send_message(
                reply_chat, f"⚠️ 查询红包失败：{_esc(red_packet_api_error(e))}",
                parse_mode="html", reply_to=reply_to, link_preview=False,
            )
            return
        except Exception as e:
            log.warning("Red packet inspect failed for %s: %s", mid, e)
            await self.bot.send_message(
                reply_chat, f"⚠️ 查询红包失败：{_esc(type(e).__name__)}",
                parse_mode="html", reply_to=reply_to, link_preview=False,
            )
            return

        cleared_uncertain, is_settled = reconcile_red_packet_uncertain(
            self._red_packet_uncertain, mid, view, from_cover_inspect=True,
        )
        status = str(view.get("redPacketStatus") or "").strip()
        view_detail = view.get("detail") if isinstance(view.get("detail"), dict) else None
        view_amt = int(view_detail.get("amountCents") or 0) if view_detail else 0
        if cleared_uncertain or is_settled:
            await self._sync_bridged_red_packet_msg(
                mid, None, red_packet_status=status,
                claimed_cents=view_amt if (status == "opened" and view_amt > 0) else 0,
                inline_msg_id=inline_msg_id,
            )

        text, buttons = self._render_bot_red_packet_view(view, mid=mid, rpid=rpid, offset=0)
        await self.bot.send_message(
            reply_chat, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
        )

    # --- callback: persistent `rpr:<rpid>` refresh status after unknown -----------
    async def _on_red_packet_refresh_callback(self, event, raw_rpid: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        chat_id = event.chat_id
        msg_id = _cb_msg_id(event)
        inline_msg_id = _cb_inline_msg_id(event)
        if inline_msg_id is None and (chat_id is None or msg_id is None):
            await event.answer("无法定位该红包消息", alert=True)
            return

        mid, thread_id, rpid = await self._resolve_red_packet_target(raw_rpid, chat_id, msg_id)
        if not mid:
            await event.answer("找不到该红包对应的微信消息记录", alert=True)
            return
        if inline_msg_id is not None:
            if ser := serialize_inline_msg_id(inline_msg_id):
                self.store.set_red_packet_inline_msg(mid, ser, wx_thread=thread_id)
        is_bridged = True if inline_msg_id is not None else self._is_bridged_msg(mid, thread_id, chat_id, msg_id)
        try:
            view = await self.wx.red_packet(mid, detail=False)
        except WeChatError as e:
            await event.answer(red_packet_api_error(e)[:180], alert=True)
            return
        except Exception as e:
            log.warning("Red packet refresh failed for %s: %s", mid, e)
            await event.answer(f"刷新失败：{type(e).__name__}", alert=True)
            return

        _, is_settled = reconcile_red_packet_uncertain(
            self._red_packet_uncertain, mid, view, from_cover_inspect=True,
        )
        status = str(view.get("redPacketStatus") or "").strip()
        detail = view.get("detail") if isinstance(view.get("detail"), dict) else None
        amt_cents = int(detail.get("amountCents") or 0) if detail else 0
        await self._sync_bridged_red_packet_msg(
            mid, None, red_packet_status=status,
            claimed_cents=amt_cents if (status == "opened" and amt_cents > 0) else 0,
            chat_id=chat_id if is_bridged else None,
            msg_id=msg_id if is_bridged else None,
            inline_msg_id=inline_msg_id,
        )
        if not is_bridged:
            url = self._red_packet_link_for_rpid(rpid)
            if mid in self._red_packet_uncertain:
                det_btn = Button.url("📋 查看详情", url) if url else Button.inline("📋 查看详情", f"rpv:{rpid}".encode("utf-8"))
                nb_btns = [
                    [Button.inline("🔄 刷新状态", f"rpr:{rpid}".encode("utf-8"))],
                    [det_btn],
                ]
            elif is_settled or not view.get("canOpen"):
                det_btn = Button.url("🧧 查看红包详情", url) if url else Button.inline("🧧 查看红包详情", f"rpv:{rpid}".encode("utf-8"))
                nb_btns = [[det_btn]]
            else:
                det_btn = Button.url("📋 查看详情", url) if url else Button.inline("📋 查看详情", f"rpv:{rpid}".encode("utf-8"))
                nb_btns = [
                    [Button.inline("🧧 拆红包", f"rpo:{rpid}".encode("utf-8"))],
                    [det_btn],
                ]
            await self._edit_red_packet_msg_buttons(chat_id, msg_id, nb_btns, inline_msg_id=inline_msg_id)

        detail = view.get("detail") if isinstance(view.get("detail"), dict) else None
        amt_cents = int(detail.get("amountCents") or 0) if detail else 0
        if mid in self._red_packet_uncertain:
            toast = "暂未能确认红包状态，请在手机微信核对后再刷新"
        elif status == "opened":
            toast = f"已确认领取：{format_cents(amt_cents)}" if amt_cents > 0 else "已确认：你已领取该红包"
        elif status in ("all_opened", "expired"):
            toast = _SETTLED_HINTS.get(status, "红包已结束")
        elif view.get("canOpen"):
            toast = "红包仍可领取，已恢复拆红包按钮"
        else:
            toast = "状态已刷新"
        await event.answer(toast)

    def _render_bot_red_packet_view(
        self,
        view: dict,
        *,
        mid: str,
        rpid: str,
        offset: int = 0,
        can_open_override: bool | None = None,
    ) -> tuple[str, list | None]:
        detail = view.get("detail") if isinstance(view.get("detail"), dict) else None
        raw_can_open = bool(view.get("canOpen")) if can_open_override is None else bool(can_open_override)
        effective_can_open = raw_can_open and (mid not in self._red_packet_uncertain)
        detail_btn = None
        if detail is None and view.get("canViewDetails"):
            detail_btn = Button.inline("📜 查看领取记录", self._make_ui_token({
                "action": "rp_detail",
                "mid": mid,
                "rpid": rpid,
                "can_open": effective_can_open,
            }))
        next_btn = None
        if detail and detail.get("nextOffset") is not None and detail.get("beforeTimestamp"):
            next_btn = Button.inline("下一页 ➡️", self._make_ui_token({
                "action": "rp_more",
                "mid": mid,
                "rpid": rpid,
                "offset": int(detail["nextOffset"]),
                "before_ts": str(detail["beforeTimestamp"]),
                "can_open": effective_can_open,
            }))
        first_page_btn = None
        if offset > 0:
            first_page_btn = Button.inline("⬅️ 返回首页", self._make_ui_token({
                "action": "rp_detail",
                "mid": mid,
                "rpid": rpid,
                "can_open": effective_can_open,
            }))
        refresh_btn = Button.inline("🔄 刷新", self._make_ui_token({
            "action": "rp_refresh",
            "mid": mid,
            "rpid": rpid,
            "detail": detail is not None,
            "can_open": effective_can_open,
        }))
        return format_red_packet_view_card(
            view,
            rpid=rpid,
            offset=offset,
            can_open_override=effective_can_open,
            detail_btn=detail_btn,
            next_btn=next_btn,
            first_page_btn=first_page_btn,
            refresh_btn=refresh_btn,
        )

    # --- callback: short-lived UI tokens (`rp_*`) ---------------------------------
    async def on_red_packet_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信尚未登录，请先 /wxlogin", alert=True)
            return
        action = str(payload.get("action") or "")
        mid = str(payload.get("mid") or "").strip()
        rpid = str(payload.get("rpid") or "").strip()
        if not mid:
            await event.answer("红包参数无效", alert=True)
            return
        try:
            if action == "rp_detail":
                await event.answer("正在加载领取记录…")
                view = await self.wx.red_packet(mid, detail=True)
                _, is_settled = reconcile_red_packet_uncertain(
                    self._red_packet_uncertain, mid, view, from_cover_inspect=False,
                )
                status = str(view.get("redPacketStatus") or "").strip()
                if is_settled:
                    vd = view.get("detail") if isinstance(view.get("detail"), dict) else None
                    va = int(vd.get("amountCents") or 0) if vd else 0
                    await self._sync_bridged_red_packet_msg(
                        mid, None, red_packet_status=status,
                        claimed_cents=va if (status == "opened" and va > 0) else 0,
                    )
                can_open = bool(payload.get("can_open")) and not is_settled and (mid not in self._red_packet_uncertain)
                text, buttons = self._render_bot_red_packet_view(
                    view, mid=mid, rpid=rpid, offset=0, can_open_override=can_open,
                )
                await self._edit_ui_msg(event, text, buttons)
            elif action == "rp_more":
                offset = int(payload.get("offset") or 0)
                before_ts = str(payload.get("before_ts") or "").strip()
                if offset <= 0 or not before_ts:
                    await event.answer("分页参数无效", alert=True)
                    return
                await event.answer("正在加载下一页…")
                view = await self.wx.red_packet(mid, detail=True, offset=offset, before_timestamp=before_ts)
                _, is_settled = reconcile_red_packet_uncertain(
                    self._red_packet_uncertain, mid, view, from_cover_inspect=False,
                )
                can_open = bool(payload.get("can_open")) and not is_settled and (mid not in self._red_packet_uncertain)
                text, buttons = self._render_bot_red_packet_view(
                    view, mid=mid, rpid=rpid, offset=offset, can_open_override=can_open,
                )
                await self._edit_ui_msg(event, text, buttons)
            elif action == "rp_refresh":
                await event.answer("正在刷新…")
                want_detail = bool(payload.get("detail"))
                view = await self.wx.red_packet(mid, detail=want_detail)
                cleared_uncertain, is_settled = reconcile_red_packet_uncertain(
                    self._red_packet_uncertain, mid, view, from_cover_inspect=not want_detail,
                )
                status = str(view.get("redPacketStatus") or "").strip()
                if cleared_uncertain or is_settled:
                    vd = view.get("detail") if isinstance(view.get("detail"), dict) else None
                    va = int(vd.get("amountCents") or 0) if vd else 0
                    await self._sync_bridged_red_packet_msg(
                        mid, None, red_packet_status=status,
                        claimed_cents=va if (status == "opened" and va > 0) else 0,
                    )
                if want_detail:
                    can_open_ov: bool | None = (
                        bool(payload.get("can_open"))
                        and not is_settled
                        and (mid not in self._red_packet_uncertain)
                    )
                else:
                    can_open_ov = bool(view.get("canOpen")) and (mid not in self._red_packet_uncertain)
                text, buttons = self._render_bot_red_packet_view(
                    view, mid=mid, rpid=rpid, offset=0, can_open_override=can_open_ov,
                )
                await self._edit_ui_msg(event, text, buttons)
            else:
                await event.answer()
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 查询红包失败：{_esc(red_packet_api_error(e))}")
            await event.answer("操作失败")
        except Exception as e:
            log.exception("Red packet UI action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 查询红包失败：{_esc(type(e).__name__)}")
            await event.answer("操作失败")
