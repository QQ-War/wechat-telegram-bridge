"""WeChat voice/video calls signaling loop, call cards, incoming reject, and outgoing /call."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import secrets
import time
from contextvars import ContextVar
from datetime import datetime

import httpx
from telethon import Button, errors

from . import tghtml
from .formatting import (
    CALL_INVITEES_SHOWN,
    DIAL_PICK_PAGE,
    DIAL_PICK_SHOWN,
    _call_summary_detail,
    _call_time_line,
    _card,
    _esc,
    _format_duration,
    _member_name,
    _short,
)
from .wechat import WeChatError, is_group_id

log = logging.getLogger("bridge")

# call.peer_status (agent-wechat >= 3.3): the peer's phone rang / why an outgoing direct call never connected.
_PEER_RINGING_TEXT = "🔔 对方手机已响铃，等待接听…"
_PEER_UNANSWERED_TEXT = {
    "rejected": "⚪ 呼叫未接通（对方已拒绝）",
    "busy": "⚪ 呼叫未接通（对方忙线）",
    "no_response": "⚪ 呼叫未接通（对方无应答）",
    "left": "⚪ 呼叫未接通（对方已挂断）",
}

# agent-wechat v4.4.0 (#1160): merge a live type-50 call record arriving shortly after a live
# direct call card ended, upgrading vague card statuses and avoiding duplicate messages.
_CALL_RECORD_MERGE_WINDOW_SECONDS = 90.0
_OUTGOING_ONLY_CALL_OUTCOMES = frozenset({
    "canceled",
    "declined_by_peer",
    "busy_peer",
    "not_answered_by_peer",
    "unsupported_by_peer",
})
_INCOMING_ONLY_CALL_OUTCOMES = frozenset({
    "canceled_by_peer",
    "declined",
    "busy",
    "not_answered",
    "answered_elsewhere",
    "declined_elsewhere",
})
_UNCONNECTED_CALL_OUTCOMES = _OUTGOING_ONLY_CALL_OUTCOMES | _INCOMING_ONLY_CALL_OUTCOMES | {"not_connected"}
# Modern server VoIPBubbleMsg records omit <wording_type> (outcome None) or carry an unmapped code
# ("unknown"), e.g. WeChat's "通话中断" bubble after hanging up via agent-wechat; a recently ended
# connected call card should absorb those instead of forwarding a duplicate message.
_CONNECTED_CALL_OUTCOMES = frozenset({"connected", "ended", "unknown", ""})
_CALL_DURATION_RE = re.compile(
    r"(?:(?:通话时长|通話時長|duration)\s*[:：]?\s*|^)(\d{1,3}):(\d{2})(?::(\d{2}))?\b",
    re.IGNORECASE,
)
_CALL_BACKOFF_RESET_UPTIME = 5.0
_MAX_INVITEES = 100
_DIAL_REQUEST_TTL = 600.0
_UNSET = object()
_DEFER_CALL_CARD: ContextVar[bool] = ContextVar("bridge_defer_call_card", default=False)


def _parse_call_timestamp(raw: object) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw) if raw > 0 else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _call_record_duration_seconds(summary: dict) -> int | None:
    """Return positive call duration in seconds from summary.durationSeconds or displayText."""
    raw = summary.get("durationSeconds")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        sec = int(raw)
        if sec > 0:
            return sec
    display = summary.get("displayText")
    if isinstance(display, str):
        m = _CALL_DURATION_RE.search(display.strip())
        if m:
            a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
            sec = a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
            if sec > 0:
                return sec
    return None


def _call_event_key(event: dict) -> str | None:
    """Ordering key for a calls WebSocket frame; None means wait for pending offer registrations."""
    etype = event.get("type") or ""
    if etype in ("track.added", "track.updated", "track.removed"):
        return f"track:{event.get('callId') or ''}"
    if etype == "call.offered":
        offer = event.get("offer")
        cid = offer.get("callId") if isinstance(offer, dict) else ""
        return f"call:{cid or ''}"
    if etype == "call.pending":
        offer = event.get("offer")
        if isinstance(offer, dict) and offer.get("callId"):
            return f"call:{offer['callId']}"
        return None
    if etype == "call.state":
        call = event.get("call")
        cid = call.get("callId") if isinstance(call, dict) else ""
        return f"call:{cid or ''}"
    if etype in ("call.control", "call.peer_status", "call.invitation_result", "participant.updated"):
        return f"call:{event.get('callId') or ''}"
    if etype == "conference.invitations":
        return "conf:invitations"
    return "misc"


def _webapp():
    """Lazily import bridge.webapp (and aiohttp) only when the Web App / Mini App is used."""
    from . import webapp
    return webapp


def _dial_request_ttl() -> float:
    import sys

    mod = sys.modules.get("bridge.webapp.calls")
    if mod is not None and hasattr(mod, "DIAL_REQUEST_TTL"):
        return float(mod.DIAL_REQUEST_TTL)
    return _DIAL_REQUEST_TTL


def _max_invitees() -> int:
    import sys

    mod = sys.modules.get("bridge.webapp.calls")
    if mod is not None and hasattr(mod, "MAX_INVITEES"):
        return int(mod.MAX_INVITEES)
    return _MAX_INVITEES


class CallsMixin:
    """Mixin on Bridge handling WeChat incoming/outgoing calls and group conference calls."""

    async def _run_calls_session(self, sock, hello: dict) -> bool:
        """Process one calls WebSocket session without blocking frame reads on slow chat creation."""
        received_post_hello = False
        key_tail: dict[str, asyncio.Task] = {}
        in_flight: set[asyncio.Task] = set()

        async def _handle_deferred(ev: dict) -> None:
            tok = _DEFER_CALL_CARD.set(True)
            try:
                await self.handle_call_event(ev)
            finally:
                _DEFER_CALL_CARD.reset(tok)

        async def _run_ev(
            key: str | None,
            ev: dict,
            wait_tasks: tuple[asyncio.Task, ...],
        ) -> None:
            try:
                for prev in wait_tasks:
                    if not prev.done():
                        await prev
                await _handle_deferred(ev)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Failed to handle WeChat call event %s", ev.get("type"))
            finally:
                if key is not None and key_tail.get(key) is asyncio.current_task():
                    key_tail.pop(key, None)

        try:
            await _handle_deferred(hello)
            async for ev in sock.events():
                received_post_hello = True
                key = _call_event_key(ev)
                if key is None:
                    waits = tuple(t for k, t in list(key_tail.items()) if k.startswith("call:") and not t.done())
                else:
                    prev = key_tail.get(key)
                    waits = (prev,) if (prev is not None and not prev.done()) else ()
                task = asyncio.create_task(_run_ev(key, ev, waits))
                if key is not None:
                    key_tail[key] = task
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
            if in_flight:
                await asyncio.gather(*list(in_flight), return_exceptions=True)
            return received_post_hello
        except asyncio.CancelledError:
            pending = [t for t in list(in_flight) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            raise

    async def calls_loop(self) -> None:
        backoff = 1.0
        warned_disabled = False
        while True:
            sock = None
            connected_at: float | None = None
            received_post_hello = False
            try:
                sock, hello = await self.wx.calls_socket()
                self._calls_sock = sock
                connected_at = time.monotonic()
                warned_disabled = False
                received_post_hello = await self._run_calls_session(sock, hello)
                log.warning("Calls WebSocket ended; reconnecting")
            except WeChatError as e:
                if e.status in (403, 404, 501) or e.code in (
                    "forbidden", "unsupported", "unsupported_protocol_version", "invalid_protocol_version"
                ):
                    if not warned_disabled:
                        log.info("WeChat calls WebSocket unavailable (%s); incoming call notifications paused", e.code)
                        warned_disabled = True
                    await asyncio.sleep(self._calls_retry_sleep)
                    continue
                log.warning("Calls WebSocket error: %s; retrying in %.0fs", e, backoff)
            except (OSError, asyncio.TimeoutError, httpx.HTTPError) as e:
                log.warning("Calls WebSocket connection error: %s; retrying in %.0fs", e, backoff)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Calls WebSocket unexpected error: %s; retrying in %.0fs", e, backoff)
            finally:
                if sock is not None:
                    if self._calls_sock is sock:
                        self._calls_sock = None
                    await sock.close()
            if received_post_hello or (
                connected_at is not None and time.monotonic() - connected_at >= _CALL_BACKOFF_RESET_UPTIME
            ):
                backoff = 1.0
            delay = backoff + random.uniform(0.0, min(1.0, backoff * 0.25))
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)

    async def handle_call_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "hello":
            if fmt := event.get("audioFormat"):
                self._calls_audio_format = fmt
            self._calls_client_id = event.get("clientId") or ""
            self._calls_caps = event.get("capabilities") or {}
            self._calls_video_caps = event.get("videoCapabilities") or {}
            live_ids = {
                x.get("callId")
                for x in (event.get("currentOffer"), event.get("currentPendingOffer"), event.get("currentCall"))
                if isinstance(x, dict) and x.get("callId")
            }
            for cid, entry in list(self._active_calls.items()):
                if not entry["terminal"] and cid not in live_ids:
                    entry["terminal"] = True
                    entry["stage"] = "ended"
                    if not self._call_status_final(entry):
                        entry["status_text"] = (
                            "⚪ 通话已结束" if entry["was_connected"]
                            else "⚪ 呼叫已结束或状态已重置" if entry.get("direction") == "outgoing"
                            else "⚪ 来电已结束或状态已重置")
                    entry["offered_event"].set()
                    await self._sync_call_msg(entry)
            if offer := event.get("currentOffer"):
                await self._on_call_offer(offer, stage="offered")
            if pending := event.get("currentPendingOffer"):
                await self._on_call_offer(pending, stage="pending")
            if call := event.get("currentCall"):
                await self._on_call_state(call)
            await self._on_conf_invitations(event.get("conferenceInvitations") or [])
        elif etype == "call.pending":
            if offer := event.get("offer"):
                await self._on_call_offer(offer, stage="pending")
            else:
                for entry in list(self._active_calls.values()):
                    if not entry["terminal"] and entry["stage"] == "pending":
                        entry["terminal"] = True
                        entry["stage"] = "ended"
                        if not self._call_status_final(entry):
                            entry["status_text"] = ("⚪ 来电已结束（对方已取消）"
                                                    if entry.get("peer_status") == "left"
                                                    else "⚪ 来电已取消或已在其他设备处理")
                        entry["offered_event"].set()
                        await self._sync_call_msg(entry)
        elif etype == "call.offered":
            if offer := event.get("offer"):
                await self._on_call_offer(offer, stage="offered")
        elif etype == "call.state":
            if call := event.get("call"):
                await self._on_call_state(call)
        elif etype == "conference.invitations":
            await self._on_conf_invitations(event.get("invitations") or [])
        elif etype == "call.invitation_result":
            await self._on_invitation_result(event)
        elif etype in ("track.added", "track.updated", "track.removed"):
            if self.web_app is not None:
                await self.web_app.on_track_event(event)
            await self.on_wx_track_event_voip(event)
        elif etype == "call.control":
            await self._on_call_control(event)
        elif etype == "call.peer_status":
            await self._on_peer_status(event)
        elif etype == "participant.updated":
            await self._on_participant_updated(event)
        elif etype == "call.error":
            log.warning("WeChat call error event: %s", event.get("code"))

    async def _resolve_call_target(self, thread_id: str, caller_id: str,
                                   kind: str) -> tuple[dict | None, str]:
        """(thread, caller's name, my remark first); thread None when the chat is not bridged."""
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            name = thread_id
            if not is_group_id(thread_id):
                try:
                    name = (await self.wx.contact(thread_id)).get("displayName") or thread_id
                except WeChatError:
                    pass
            thread = {"id": thread_id, "kind": "group" if kind == "conference" or is_group_id(thread_id) else "direct",
                      "displayName": name}
        if not self._allowed(thread):
            return None, ""
        if caller_id == thread_id and not is_group_id(thread_id):
            caller_name = (await self._named_thread(thread)).get("displayName") or caller_id
        else:
            caller_name = await self._sender_name({"threadId": thread_id, "senderId": caller_id})
        return thread, caller_name or caller_id

    async def _send_call_tg_msg(
        self, thread: dict, text: str, buttons=None, *, chat: int | None | object = _UNSET,
    ) -> tuple[int, int] | None:
        if chat is _UNSET:
            chat = await self.ensure_chat(thread)
        if chat is None:
            if getattr(self, "bot_only", False) and not getattr(self, "topics", False) and self.owner_id:
                sent = await self._rich_call_msg(self.bot.send_message, self.owner_id, text, buttons=buttons,
                                                 link_preview=False)
                return self.owner_id, sent.id
            return None
        for retry in (False, True):
            topic = self._topic_for(chat, thread["id"])
            try:
                sent = await self._rich_call_msg(self.bot.send_message, chat, text, buttons=buttons,
                                                 link_preview=False, **({"reply_to": topic} if topic else {}))
                return chat, sent.id
            except Exception as e:
                if retry or not await self._drop_dead_dest(chat, thread, e):
                    raise
                chat = await self.ensure_chat(thread)
                if not chat:
                    return None
        return None

    async def _rich_call_msg(self, send, *args, **kw):
        """Send or edit a call card with Telegram's date entity; if Telegram refuses it, drop it for good."""
        text = args[-1]
        if self._tg_time_ok or "<tg-time" not in text:
            try:
                return await send(*args, parse_mode=tghtml.HTML, **kw)
            except errors.MessageNotModifiedError:
                raise
            except errors.BadRequestError as e:
                if "<tg-time" not in text or "ENTIT" not in str(getattr(e, "message", "") or e).upper():
                    raise
                log.warning("Telegram refused a date entity (%s); call cards show plain times from now on", e)
                self._tg_time_ok = False
        return await send(*args[:-1], tghtml.strip(text), parse_mode="html", **kw)

    @staticmethod
    def _call_status_final(entry: dict) -> bool:
        """The call ended by our own action: keep that status instead of a generic "ended"."""
        return bool(entry.get("rejected_by_tg") or entry.get("hungup_by_tg"))

    def _render_call(self, entry: dict) -> tuple[str, list | None]:
        outgoing = entry.get("direction") == "outgoing"
        video = entry.get("call_type") == "video"
        if entry["kind"] == "conference" and outgoing:
            title, who = ("📹 <b>微信群视频通话</b>" if video else "📞 <b>微信群语音通话</b>"), "群"
        elif entry["kind"] == "conference":
            title, who = ("📹 <b>微信群视频通话</b>" if video else "📞 <b>微信群语音通话</b>"), "发起人"
        elif outgoing:
            title, who = ("📹 <b>微信视频通话</b>" if video else "📞 <b>微信语音通话</b>"), "呼叫"
        elif video:
            title, who = "📹 <b>微信视频来电</b>", "来电人"
        else:
            title, who = "📞 <b>微信语音来电</b>", "来电人"
        lines = [f"{who}：<b>{_esc(entry['caller_name'])}</b>",
                 f"状态：{entry['status_text']}"]
        if when := _call_time_line(entry):
            lines.append(when)
        text = _card(title, lines) + self._render_group_progress(entry)
        rows: list[list] = []
        web = self.web_app
        has_voip = self.voip_ready
        if not entry["terminal"]:
            # One button per row: full-width buttons are much easier to hit on a phone.
            if entry["stage"] in ("pending", "offered"):
                if not (has_voip and self.voip_can_answer(entry)):
                    if web is not None and web.can_answer(entry) and entry.get("claimed_by") != "voip":
                        rows.append([Button.url("📹 接听" if video else "📞 接听", web.link(web.token_for_call(entry)))])
                    rows.append([Button.inline("📵 拒接", f"callrej:{entry['token']}".encode())])
            elif entry.get("answered_by_voip") and self.has_voip_session(entry["call_id"]):
                if self.voip_can_invite(entry):
                    rows.append([Button.inline("➕ 邀请更多人", f"callinv:{entry['token']}".encode())])
                label = "📴 取消呼叫" if outgoing and entry["stage"] in ("dialing", "ringing") else "📴 挂断"
                rows.append([Button.inline(label, f"callhup:{entry['token']}".encode())])
            elif web is not None and entry.get("answered_by_tg") and web.has_session(entry["call_id"]):
                rows.append([Button.url("📹 通话界面" if video else "🎧 通话界面", web.link(web.token_for_call(entry)))])
                if web.can_invite(entry):
                    rows.append([Button.inline("➕ 邀请更多人", f"callinv:{entry['token']}".encode())])
                label = "📴 取消呼叫" if outgoing and entry["stage"] in ("dialing", "ringing") else "📴 挂断"
                rows.append([Button.inline(label, f"callhup:{entry['token']}".encode())])
        return text, rows or None

    @staticmethod
    def _render_group_progress(entry: dict) -> str:
        """Extra lines for a group call we started: who was invited, who joined, whose invitation failed."""
        invitees: dict = entry.get("invitees") or {}
        if not invitees:
            return ""
        names = list(invitees.values())
        shown = "、".join(_esc(n) for n in names[:CALL_INVITEES_SHOWN])
        more = f" 等 {len(names)} 人" if len(names) > CALL_INVITEES_SHOWN else ""
        out = [f"邀请（{len(names)} 人）：{shown}{more}"]
        joined = [p for p in entry.get("participants") or [] if p.get("membership") == "joined"
                  and p.get("contactId") in invitees]
        if joined:
            out.append(f"已加入：{len(joined)} 人")
        failed = entry.get("invite_failed") or {}
        if failed:
            out.append("邀请异常：" + "、".join(f"{_esc(n)}（{why}）" for n, why in failed.values()))
        # A long list folds away: Telegram shows the first lines and a tap expands the rest.
        return "\n<blockquote expandable>" + "\n".join(out) + "</blockquote>"

    @staticmethod
    def _apply_call_control(entry: dict, ctrl: dict, *, participant_id: str = "", self_wxid: str = "") -> None:
        if not isinstance(ctrl, dict):
            return
        if participant_id and self_wxid and participant_id == self_wxid:
            return
        kind = ctrl.get("kind")
        if kind == "camera" and "enabled" in ctrl:
            val = bool(ctrl["enabled"])
            entry["remote_camera"] = val
            if participant_id:
                entry.setdefault("participant_cameras", {})[participant_id] = val
            if participant_id and entry.get("participants"):
                for p in entry["participants"]:
                    if isinstance(p, dict) and participant_id in (p.get("participantId"), p.get("contactId")):
                        p["cameraEnabled"] = val
                        for key in (p.get("participantId"), p.get("contactId")):
                            if key:
                                entry.setdefault("participant_cameras", {})[str(key)] = val
        elif kind == "microphone" and "muted" in ctrl:
            muted = bool(ctrl["muted"])
            entry["remote_muted"] = muted
            if participant_id and entry.get("participants"):
                for p in entry["participants"]:
                    if isinstance(p, dict) and participant_id in (p.get("participantId"), p.get("contactId")):
                        p["microphoneEnabled"] = not muted

    async def _warm_participant_names(self, entry: dict) -> None:
        if entry.get("kind") != "conference" or not entry.get("participants"):
            return
        invitees = entry.get("invitees") or {}
        pnames = entry.setdefault("participant_names", {})
        thread_id = entry.get("thread_id") or ""
        for p in entry["participants"]:
            if not isinstance(p, dict):
                continue
            cid = str(p.get("contactId") or "").strip()
            if not cid or cid == self._self_wxid or cid in invitees or cid in pnames:
                continue
            try:
                name = await self._sender_name({"threadId": thread_id, "senderId": cid})
                if name:
                    pnames[cid] = name
            except Exception:
                pass

    async def _on_call_control(self, event: dict) -> None:
        entry = self._active_calls.get(event.get("callId") or "")
        if entry is None:
            return
        self._apply_call_control(
            entry, event.get("control") or {},
            participant_id=str(event.get("participantId") or ""),
            self_wxid=self._self_wxid,
        )
        await self.on_wx_remote_camera_changed_voip(entry)
        if self.web_app is not None:
            await self.web_app.push_state(entry)

    async def _on_peer_status(self, event: dict) -> None:
        """Direct-call peer signaling status (agent-wechat >= 3.3): rings, rejects, busy, no answer, hung up."""
        entry = self._active_calls.get(event.get("callId") or "")
        status = event.get("status")
        if entry is None or entry["kind"] != "direct" or entry["terminal"] or not isinstance(status, dict):
            return
        pid = str(event.get("participantId") or "")
        if pid and self._self_wxid and pid == self._self_wxid:
            return
        kind = str(status.get("kind") or "")
        if not kind:
            return
        # Only statuses seen while the call is live count, so a "left" after our own hangup can't blame the peer.
        entry["peer_status"] = kind
        if (kind == "acknowledged" and entry.get("direction") == "outgoing"
                and entry["stage"] in ("dialing", "ringing")):
            entry["status_text"] = _PEER_RINGING_TEXT
            await self._sync_call_msg(entry)

    @staticmethod
    def _ended_text(entry: dict, *, outgoing: bool, group_out: bool) -> str:
        peer = entry.get("peer_status") if entry["kind"] == "direct" else None
        if entry["was_connected"]:
            return "⚪ 通话已结束（对方已挂断）" if peer == "left" else "⚪ 通话已结束"
        if group_out:
            return "⚪ 群通话未能发起"
        if outgoing:
            return _PEER_UNANSWERED_TEXT.get(peer or "", "⚪ 呼叫未接通（对方未接听、已拒绝或忙线）")
        return "⚪ 来电已结束（对方已取消）" if peer == "left" else "⚪ 来电已结束（未接听或已取消）"

    async def _on_participant_updated(self, event: dict) -> None:
        entry = self._active_calls.get(event.get("callId") or "")
        part = event.get("participant")
        if entry is None or not isinstance(part, dict):
            return
        if event.get("revision") is not None:
            entry["revision"] = event["revision"]
        parts = list(entry.get("participants") or [])
        pid, cid = part.get("participantId"), part.get("contactId")
        replaced = False
        for i, old in enumerate(parts):
            if (pid and old.get("participantId") == pid) or (cid and old.get("contactId") == cid):
                parts[i] = {**old, **part}
                replaced = True
                break
        if not replaced:
            parts.append(part)
        if "cameraEnabled" in part:
            val = bool(part["cameraEnabled"])
            for key in (pid, cid):
                if key:
                    entry.setdefault("participant_cameras", {})[str(key)] = val
        entry["participants"] = parts
        await self._warm_participant_names(entry)
        await self.on_wx_remote_camera_changed_voip(entry)
        await self._sync_call_msg(entry)

    async def _on_invitation_result(self, event: dict) -> None:
        call_id = event.get("callId") or ""
        entry = self._active_calls.get(call_id)
        if entry is None:
            # The results of a group call we are starting can beat the dial command's own result.
            if call_id:
                self._orphan_invite_results.setdefault(call_id, []).append(event)
                while len(self._orphan_invite_results) > 20:
                    self._orphan_invite_results.pop(next(iter(self._orphan_invite_results)))
            return
        invitees = entry.get("invitees") or {}
        failed = entry.setdefault("invite_failed", {})
        for r in event.get("results") or []:
            cid = r.get("contactId") or ""
            status = r.get("status")
            if r.get("verificationRequired"):
                why = "需要验证"
            elif status == "rejected":
                why = "被拒绝"
            elif status in ("unknown", "uncertain"):
                why = "结果未知"
            else:
                failed.pop(cid, None)
                continue
            failed[cid] = (invitees.get(cid) or cid, why)
        await self._sync_call_msg(entry)

    @staticmethod
    def _render_key(text: str, buttons: list | None) -> tuple:
        return text, tuple(getattr(b, "text", "") for row in (buttons or []) for b in row)

    async def _finalize_outgoing_call_msg(self, entry: dict, text: str, render_key: tuple) -> bool:
        """Delete `/call` and repost the ended outgoing call record from the user's own account.

        Returns True when the user-side call record now owns the entry (no bot edit needed).
        """
        chat_id = entry["chat_id"]
        cmd_msg_id = entry.get("cmd_msg_id")
        bot_cmd_msg_id = entry.get("bot_cmd_msg_id")
        if isinstance(cmd_msg_id, int):
            entry["cmd_msg_id"] = None
            entry["bot_cmd_msg_id"] = None
            await self._delete_call_cmd_msg(chat_id, cmd_msg_id, bot_cmd_msg_id)

        user_client = getattr(self, "user", None)
        use_user = (
            not self.bot_only
            and user_client is not None
            and hasattr(user_client, "send_message")
        )
        if not use_user:
            return False

        old_bot_msg_id = entry.get("msg_id")
        topic = self._topic_for(chat_id, entry["thread_id"])
        silent = bool(getattr(getattr(self, "cfg", None), "bridge", None) and self.cfg.bridge.outgoing_silent)
        send_kw: dict = {"link_preview": False, "silent": silent}
        if topic is not None:
            send_kw["reply_to"] = topic

        try:
            sent = await self._send_as_user_guarded(
                chat_id,
                lambda: self._rich_call_msg(user_client.send_message, chat_id, text, **send_kw),
                has_media=False,
                html_text=text,
            )
        except Exception as e:
            log.info("Could not repost outgoing call record %s via user client in %s: %s",
                     entry["call_id"], chat_id, e)
            return False

        sent_id = getattr(sent, "id", None)
        entry["msg_owner"] = "user"
        entry["msg_id"] = sent_id if isinstance(sent_id, int) else None
        entry["_last_render"] = render_key
        if isinstance(sent_id, int):
            for wx_id, wx_srv in entry.get("_merged_wx_msgs") or ():
                self.store.map_message(chat_id, "user", sent_id, entry["thread_id"], wx_id, wx_srv)

        if isinstance(old_bot_msg_id, int):
            try:
                await self.bot.delete_messages(chat_id, [old_bot_msg_id])
            except Exception as e:
                log.info("Could not delete outgoing bot call card %s in %s: %s",
                         old_bot_msg_id, chat_id, e)
                try:
                    await self._rich_call_msg(
                        self.bot.edit_message, chat_id, old_bot_msg_id, text,
                        buttons=None, link_preview=False,
                    )
                except Exception:
                    pass
        return True

    async def _sync_call_msg(self, entry: dict) -> None:
        if self.web_app is not None:
            try:
                await self.web_app.on_entry_changed(entry)
            except Exception:
                log.exception("Could not update the call page for %s", entry.get("call_id"))
        try:
            await self.on_wx_call_entry_changed_voip(entry)
        except Exception:
            log.exception("Could not update native VoIP state for %s", entry.get("call_id"))
        if entry["terminal"] and entry.get("direction") == "outgoing" and entry["kind"] == "conference":
            await self._close_call_invites(entry)
        if entry["terminal"] and not entry.get("terminal_at"):
            entry["terminal_at"] = time.monotonic()
        if entry["terminal"] and entry.get("connected_at") and not entry.get("ended_at"):
            entry["ended_at"] = time.time()
        lock = entry.setdefault("_msg_lock", asyncio.Lock())
        async with lock:
            if not entry.get("chat_id") or not entry.get("msg_id"):
                return
            text, buttons = self._render_call(entry)
            render_key = self._render_key(text, buttons)
            if (
                entry["terminal"]
                and entry.get("direction") == "outgoing"
                and not entry.get("_outgoing_finalized")
            ):
                entry["_outgoing_finalized"] = True
                if await self._finalize_outgoing_call_msg(entry, text, render_key):
                    return
            if entry.get("_last_render") == render_key:
                return
            if entry.get("msg_owner") == "user":
                user_client = getattr(self, "user", None)
                if user_client is None or not hasattr(user_client, "edit_message"):
                    entry["_last_render"] = render_key
                    return
                try:
                    await self._rich_call_msg(user_client.edit_message, entry["chat_id"], entry["msg_id"], text,
                                              link_preview=False)
                    entry["_last_render"] = render_key
                except errors.MessageNotModifiedError:
                    entry["_last_render"] = render_key
                except Exception as e:
                    log.info("Could not update user call record message for %s: %s", entry["call_id"], e)
                return
            try:
                await self._rich_call_msg(self.bot.edit_message, entry["chat_id"], entry["msg_id"], text,
                                          buttons=buttons, link_preview=False)
                entry["_last_render"] = render_key
            except errors.MessageNotModifiedError:
                entry["_last_render"] = render_key
            except Exception as e:
                log.info("Could not update call notification message for %s: %s", entry["call_id"], e)

    def _prune_calls(self) -> None:
        if len(self._active_calls) <= 200:
            return
        for cid, entry in list(self._active_calls.items()):
            if (
                entry["terminal"]
                and not (self.web_app and self.web_app.has_session(cid))
                and not self.has_voip_session(cid)
            ):
                self._active_calls.pop(cid, None)
                self._call_tokens.pop(entry["token"], None)
            if len(self._active_calls) <= 150:
                break

    async def _try_merge_call_record(self, msg: dict) -> bool:
        """Absorb a live type-50 call record into a recently ended direct call card for the same chat.

        Returns True when the record was merged into an existing card (preventing a duplicate message).
        Incoming calls answered on another device (e.g. phone) that later emit a duration record are
        matched by elapsed time ~= call duration and updated in place on the incoming call card.
        """
        thread_id = str(msg.get("threadId") or "")
        if not thread_id or is_group_id(thread_id):
            return False
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        outcome = str(summary.get("outcome") or "").strip()
        is_outgoing = msg.get("direction") == "outgoing"
        now = time.monotonic()

        duration_seconds = _call_record_duration_seconds(summary)
        is_elsewhere_duration = (
            not is_outgoing
            and outcome not in _UNCONNECTED_CALL_OUTCOMES
            and (duration_seconds is not None or outcome == "connected")
        )

        ambiguous_outcome = outcome in ("", "unknown")
        match: dict | None = None
        merged_elsewhere_duration = False
        for entry in reversed(list(self._active_calls.values())):
            is_closing_tg_call = bool(entry.get("hungup_by_tg"))
            if (
                entry.get("kind") != "direct"
                or entry.get("thread_id") != thread_id
                or not (entry.get("terminal") or is_closing_tg_call)
                or not entry.get("chat_id")
                or not entry.get("msg_id")
            ):
                continue
            terminal_at = entry.get("terminal_at")
            if terminal_at is None:
                if not is_closing_tg_call:
                    continue
                elapsed = 0.0
            else:
                elapsed = now - terminal_at
            entry_outgoing = entry.get("direction") == "outgoing"

            if entry.get("_record_merged"):
                can_upgrade_elsewhere = (
                    is_elsewhere_duration
                    and not entry_outgoing
                    and not entry.get("was_connected")
                    and bool(entry.get("_answered_elsewhere"))
                    and not entry.get("_duration_merged")
                    and not self._call_status_final(entry)
                )
                if not can_upgrade_elsewhere:
                    continue
                if duration_seconds is not None:
                    if elapsed < 0 or abs(elapsed - duration_seconds) > _CALL_RECORD_MERGE_WINDOW_SECONDS:
                        continue
                elif elapsed > _CALL_RECORD_MERGE_WINDOW_SECONDS:
                    continue
                match = entry
                merged_elsewhere_duration = True
                break

            if outcome in _OUTGOING_ONLY_CALL_OUTCOMES:
                if not entry_outgoing:
                    continue
            elif outcome in _INCOMING_ONLY_CALL_OUTCOMES:
                if entry_outgoing:
                    continue
            elif entry_outgoing != is_outgoing:
                continue

            if entry.get("was_connected"):
                if elapsed > _CALL_RECORD_MERGE_WINDOW_SECONDS:
                    continue
                if outcome not in _CONNECTED_CALL_OUTCOMES:
                    continue
            elif outcome in _UNCONNECTED_CALL_OUTCOMES:
                if elapsed > _CALL_RECORD_MERGE_WINDOW_SECONDS:
                    continue
            elif (
                entry_outgoing
                and is_outgoing
                and ambiguous_outcome
                and duration_seconds is None
                and elapsed <= _CALL_RECORD_MERGE_WINDOW_SECONDS
            ):
                pass
            elif (
                is_elsewhere_duration
                and not entry_outgoing
                and not self._call_status_final(entry)
                and entry.get("peer_status") != "left"
            ):
                in_window = (
                    elapsed >= 0 and abs(elapsed - duration_seconds) <= _CALL_RECORD_MERGE_WINDOW_SECONDS
                    if duration_seconds is not None
                    else elapsed <= _CALL_RECORD_MERGE_WINDOW_SECONDS
                )
                if not in_window:
                    if ambiguous_outcome and elapsed <= _CALL_RECORD_MERGE_WINDOW_SECONDS:
                        # A newer unmerged unconnected call exists for this chat and direction;
                        # don't let an older connected card steal an outcome-less bubble from it.
                        break
                    continue
                merged_elsewhere_duration = True
            else:
                if ambiguous_outcome and elapsed <= _CALL_RECORD_MERGE_WINDOW_SECONDS:
                    # A newer unmerged unconnected call exists for this chat and direction;
                    # don't let an older connected card steal an outcome-less bubble from it.
                    break
                continue
            match = entry
            break

        if match is None:
            return False

        match["_record_merged"] = True
        if outcome == "answered_elsewhere":
            match["_answered_elsewhere"] = True
        if merged_elsewhere_duration:
            match["_duration_merged"] = True
            match["_answered_elsewhere"] = True
            detail = _call_summary_detail(summary)
            if outcome == "ended" and (dur := _format_duration(duration_seconds)):
                detail = f"通话时长 {dur}"
            match["status_text"] = (
                f"⚪ 已在其他设备接听 · {_esc(detail)}" if detail else "⚪ 已在其他设备接听"
            )
            await self._sync_call_msg(match)
        elif not self._call_status_final(match) and not match.get("was_connected"):
            if detail := _call_summary_detail(summary):
                match["status_text"] = f"⚪ {_esc(detail)}"
                await self._sync_call_msg(match)
        if msg.get("id"):
            match.setdefault("_merged_wx_msgs", []).append((msg["id"], msg.get("serverId")))
            self.store.map_message(
                match["chat_id"],
                match.get("msg_owner") or "bot",
                match["msg_id"],
                thread_id,
                msg["id"],
                msg.get("serverId"),
            )
        return True

    async def _render_outgoing_call_record_card(self, thread: dict, msg: dict) -> str:
        """Render a standalone outgoing WeChat call record (e.g. dialed on phone) as a call card."""
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        media = str(summary.get("media") or "").strip().lower()
        if media == "video":
            title = "📹 <b>微信视频通话</b>"
        elif media == "voice":
            title = "📞 <b>微信语音通话</b>"
        else:
            body_low = str(msg.get("body") or "").lower()
            if "video" in body_low or "视频" in body_low:
                title = "📹 <b>微信视频通话</b>"
            elif "voice" in body_low or "语音" in body_low:
                title = "📞 <b>微信语音通话</b>"
            else:
                title = "📞 <b>微信通话</b>"

        callee_name = (
            (await self._named_thread(thread)).get("displayName")
            or thread.get("displayName")
            or thread["id"]
        )
        outcome = str(summary.get("outcome") or "").strip()
        display = str(summary.get("displayText") or "").strip()
        dur_sec = _call_record_duration_seconds(summary)
        dur_str = _format_duration(dur_sec) if dur_sec else ""
        time_line = ""
        if dur_sec is not None and dur_str:
            status = "⚪ 通话已结束（手机端）"
            ended_ts = _parse_call_timestamp(msg.get("createdAt"))
            if ended_ts is not None and ended_ts > dur_sec:
                started_ts = ended_ts - dur_sec
                at = tghtml.tg_time(started_ts, time.strftime("%H:%M", time.localtime(started_ts)))
                time_line = f"时长：<b>{dur_str}</b>（{at} 接通）"
            else:
                time_line = f"时长：<b>{dur_str}</b>"
        elif outcome in ("connected", "ended"):
            status = "⚪ 通话已结束（手机端）"
        elif outcome == "canceled" or (outcome in ("", "unknown") and display == "已取消"):
            status = "⚪ 已取消（手机端）"
        else:
            detail = _call_summary_detail(summary)
            status = f"⚪ {_esc(detail)}" if detail else "⚪ 通话已结束（手机端）"

        lines = [f"呼叫：<b>{_esc(callee_name)}</b>", f"状态：{status}"]
        if time_line:
            lines.append(time_line)
        return _card(title, lines)

    async def _send_outgoing_call_record_as_user(
        self,
        chat_id: int,
        thread: dict,
        prefix: str,
        msg: dict,
        reply_to: int | None,
        silent: bool,
    ) -> tuple[bool, list]:
        """Post an outgoing phone-side WeChat call record right-aligned via `self.user`."""
        user_client = getattr(self, "user", None)
        if (
            self.bot_only
            or user_client is None
            or not hasattr(user_client, "send_message")
            or is_group_id(thread.get("id"))
        ):
            return False, []
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        outcome = str(summary.get("outcome") or "").strip()
        if outcome in _INCOMING_ONLY_CALL_OUTCOMES:
            return False, []

        card = await self._render_outgoing_call_record_card(thread, msg)
        text = f"{prefix}{card}" if prefix else card
        top = self._topic_for(chat_id, thread["id"])
        reply = reply_to if reply_to is not None else top
        send_kw: dict = {"link_preview": False, "silent": silent}
        if reply is not None:
            send_kw["reply_to"] = reply
        try:
            sent = await self._send_as_user_guarded(
                chat_id,
                lambda: self._rich_call_msg(user_client.send_message, chat_id, text, **send_kw),
                has_media=False,
                html_text=text,
            )
            if sent is None:
                return False, []
            return True, [sent]
        except Exception as e:
            log.debug("Could not send outgoing call record via user client (%s); falling back to bot", e)
            return False, []

    def _new_call_entry(self, call_id: str, *, kind: str, call_type: str, caller_id: str, caller_name: str,
                        thread_id: str, stage: str, revision: int, phase: str | None = None) -> dict:
        self._prune_calls()
        token = secrets.token_hex(6)
        entry = {
            "call_id": call_id,
            "token": token,
            "kind": kind,
            "call_type": call_type,
            "caller_id": caller_id,
            "caller_name": caller_name,
            "thread_id": thread_id,
            "stage": stage,
            "phase": phase,
            "revision": revision,
            "chat_id": None,
            "msg_id": None,
            "msg_owner": "bot",
            "cmd_msg_id": None,
            "bot_cmd_msg_id": None,
            "terminal": False,
            "rejected_by_tg": False,
            "rejecting": False,
            "answering": False,
            "claimed_by": None,
            "answered_by_tg": False,
            "answered_by_voip": False,
            "hungup_by_tg": False,
            "was_connected": False,
            "connected_at": None,
            "offered_event": asyncio.Event(),
            "status_text": "🔔 响铃中…",
            "_last_render": None,
            "_outgoing_finalized": False,
            "_msg_lock": asyncio.Lock(),
        }
        if stage == "offered":
            entry["offered_event"].set()
        self._active_calls[call_id] = entry
        self._call_tokens[token] = call_id
        return entry

    async def _deliver_call_card(self, entry: dict, thread: dict) -> None:
        chat = await self.ensure_chat(thread)
        text, buttons = self._render_call(entry)
        res = await self._send_call_tg_msg(thread, text, buttons=buttons, chat=chat)
        if not res:
            return
        async with entry.setdefault("_msg_lock", asyncio.Lock()):
            entry["chat_id"], entry["msg_id"] = res
            entry["_last_render"] = self._render_key(text, buttons)
        # In case call state updated while ensure_chat or send_message was in flight:
        await self._sync_call_msg(entry)

    async def _on_call_offer(self, offer: dict, *, stage: str) -> None:
        call_id = offer.get("callId")
        if not call_id:
            return
        if existing := self._active_calls.get(call_id):
            if not existing["terminal"]:
                if stage == "offered" or existing["stage"] == "pending":
                    existing["stage"] = stage
                if offer.get("callType") in ("voice", "video"):
                    existing["call_type"] = offer["callType"]
                existing["revision"] = offer.get("revision", existing["revision"])
                existing["phase"] = offer.get("phase")
                if stage == "offered":
                    existing["offered_event"].set()
                await self._sync_call_msg(existing)
            return

        caller_id = offer.get("callerId") or ""
        kind = offer.get("kind") or "direct"
        thread_id = offer.get("groupId") or caller_id
        if not thread_id:
            return
        thread, caller_name = await self._resolve_call_target(thread_id, caller_id or thread_id, kind)
        if thread is None:
            return

        entry = self._new_call_entry(
            call_id, kind=kind, call_type=offer.get("callType") or "voice", caller_id=caller_id,
            caller_name=caller_name, thread_id=thread["id"], stage=stage,
            revision=offer.get("revision", 0),
            phase=offer.get("phase"),
        )
        self.maybe_start_voip_for_offer(entry)
        if _DEFER_CALL_CARD.get():
            self._spawn_bg(self._deliver_call_card(entry, thread))
        else:
            await self._deliver_call_card(entry, thread)

    async def _replay_orphan_call_state(self, call_id: str) -> None:
        """A call we just claimed may have reported its state before we knew about it."""
        if call := self._orphan_call_states.pop(call_id, None):
            await self._on_call_state(call)
        for ev in self._orphan_invite_results.pop(call_id, []):
            await self._on_invitation_result(ev)

    async def _on_call_state(self, call: dict) -> None:
        call_id = call.get("callId")
        if not call_id:
            return
        state = call.get("state") or ""
        entry = self._active_calls.get(call_id)
        if entry is None:
            if call.get("direction") != "incoming" or state in ("ending", "ended", "uncertain"):
                # Maybe a group call we are joining right now: keep it for _replay_orphan_call_state.
                self._orphan_call_states[call_id] = call
                while len(self._orphan_call_states) > 20:
                    self._orphan_call_states.pop(next(iter(self._orphan_call_states)))
                return
            caller_id = next(
                (c.get("participantId") for c in (call.get("controls") or []) if c.get("participantId")), ""
            )
            thread_id = call.get("groupId") or caller_id
            if not thread_id:
                return
            await self._on_call_offer({
                "callId": call_id,
                "revision": call.get("revision", 0),
                "kind": call.get("kind") or "direct",
                "callType": call.get("callType") or "voice",
                "callerId": caller_id,
                "groupId": call.get("groupId"),
            }, stage=state)
            entry = self._active_calls.get(call_id)
            if entry is None:
                return

        entry["revision"] = call.get("revision", entry["revision"])
        if entry["terminal"]:
            if state in ("ended", "uncertain"):
                entry["stage"] = state
            await self._sync_call_msg(entry)
            return
        conf = entry["kind"] == "conference"
        outgoing = entry.get("direction") == "outgoing"
        group_out = conf and outgoing
        if call.get("callType") in ("voice", "video"):
            entry["call_type"] = call["callType"]
        if conf and isinstance(call.get("participants"), list):
            entry["participants"] = call["participants"]
            await self._warm_participant_names(entry)
        for item in call.get("controls") or []:
            if isinstance(item, dict):
                self._apply_call_control(
                    entry, item.get("control") or {},
                    participant_id=str(item.get("participantId") or ""),
                    self_wxid=self._self_wxid,
                )
        await self.on_wx_remote_camera_changed_voip(entry)
        if state == "offered":
            entry["stage"] = "offered"
            entry["status_text"] = "🔔 响铃中…"
            entry["offered_event"].set()
        elif state in ("dialing", "ringing") and outgoing:
            entry["stage"] = state
            entry["status_text"] = ("📞 正在发起群通话…" if group_out else
                                    _PEER_RINGING_TEXT if entry.get("peer_status") == "acknowledged" else
                                    "📞 正在呼叫…" if state == "dialing" else "🔔 对方响铃中…")
        elif state in ("dialing", "ringing"):
            entry["stage"] = state
            entry["status_text"] = "🟡 正在加入…" if entry.get("answered_by_tg") else "🔔 响铃中…"
        elif state == "connecting":
            entry["stage"] = "connecting"
            entry["status_text"] = ("🟡 正在发起群通话…" if group_out else
                                    "🟡 正在加入…" if conf and entry.get("answered_by_tg") else "🟡 接通中…")
            entry["offered_event"].set()
        elif state == "connected":
            entry["stage"] = "connected"
            entry["was_connected"] = True
            entry["connected_at"] = entry.get("connected_at") or time.time()
            entry["status_text"] = (
                "🟢 群通话中（Telegram 原生发起）" if (group_out and entry.get("answered_by_voip")) else
                "🟢 群通话中（Telegram 发起）" if group_out else
                "🟢 通话中（Telegram 原生发起）" if (outgoing and entry.get("answered_by_voip")) else
                "🟢 通话中（Telegram 发起）" if outgoing else
                "🟢 通话中（Telegram 原生接听）" if entry.get("answered_by_voip") else
                "🟢 通话中（Telegram 接听）" if entry.get("answered_by_tg") else "🟢 通话中"
            )
            entry["offered_event"].set()
        elif state in ("ending", "ended"):
            entry["stage"] = state
            entry["terminal"] = True
            if not self._call_status_final(entry):
                entry["status_text"] = self._ended_text(entry, outgoing=outgoing, group_out=group_out)
            entry["offered_event"].set()
        elif state == "uncertain":
            entry["stage"] = "uncertain"
            entry["terminal"] = True
            if not self._call_status_final(entry):
                entry["status_text"] = "⚠️ 通话状态未确认"
            entry["offered_event"].set()
        await self._sync_call_msg(entry)

    def _render_invite(self, inv: dict) -> tuple[str, list | None]:
        web = self.web_app
        has_voip = self.voip_ready
        voip_handles = has_voip and self.voip_can_join(inv)
        ctype = inv.get("call_type")
        if ctype == "video":
            title = "📹 <b>微信群视频通话邀请</b>"
        elif ctype == "voice":
            title = "📞 <b>微信群语音通话邀请</b>"
        elif (voip_handles and self.voip_can_video_conf()) or (
            web is not None and not voip_handles and web.can_video(True)
        ):
            title = "📞 <b>微信群通话邀请</b>"
        else:
            title = "📞 <b>微信群语音通话邀请</b>"
        text = _card(title,
                     [f"发起人：<b>{_esc(inv['caller_name'])}</b>",
                      f"状态：{inv['status_text']}"])
        if web is not None and not voip_handles and inv.get("live") and web.can_join():
            return text, [[Button.url("📞 加入", web.link(web.token_for_invite(inv)))]]
        return text, None

    async def _deliver_conf_invite_card(self, inv_id: str, entry: dict, thread: dict) -> None:
        chat = await self.ensure_chat(thread)
        if not entry["live"] and not entry.get("joined_call"):
            return
        if joined_cid := entry.get("joined_call"):
            joined_entry = self._active_calls.get(joined_cid)
            if joined_entry is not None and not joined_entry.get("msg_id"):
                text, buttons = self._render_call(joined_entry)
                res = await self._send_call_tg_msg(thread, text, buttons=buttons, chat=chat)
                if res:
                    entry["chat_id"], entry["msg_id"] = res
                    async with joined_entry.setdefault("_msg_lock", asyncio.Lock()):
                        joined_entry["chat_id"], joined_entry["msg_id"] = res
                        joined_entry["_last_render"] = self._render_key(text, buttons)
                    await self._sync_call_msg(joined_entry)
            return
        text, buttons = self._render_invite(entry)
        res = await self._send_call_tg_msg(thread, text, buttons=buttons, chat=chat)
        if not res:
            if self._conf_invites.get(inv_id) is entry:
                self._conf_invites.pop(inv_id, None)
            return
        entry["chat_id"], entry["msg_id"] = res
        if joined_cid := entry.get("joined_call"):
            joined_entry = self._active_calls.get(joined_cid)
            if joined_entry is not None and not joined_entry.get("msg_id"):
                async with joined_entry.setdefault("_msg_lock", asyncio.Lock()):
                    joined_entry["chat_id"], joined_entry["msg_id"] = res
                await self._sync_call_msg(joined_entry)
            return
        if not entry["live"] and not entry.get("joined_call"):
            final_text, _ = self._render_invite(entry)
            try:
                await self.bot.edit_message(entry["chat_id"], entry["msg_id"], final_text, buttons=None,
                                            parse_mode="html", link_preview=False)
            except errors.MessageNotModifiedError:
                pass
            except Exception as e:
                log.info("Could not update conference invitation %s: %s", inv_id, e)

    async def _on_conf_invitations(self, invitations: list[dict]) -> None:
        current = {inv.get("invitationId"): inv for inv in invitations if inv.get("invitationId")}
        for inv_id in list(self._conf_invites):
            if inv_id in current:
                continue
            old = self._conf_invites.pop(inv_id)
            old["live"] = False
            if old.get("joined_call"):
                continue  # the invitation message now shows the call we joined
            old["status_text"] = "⚪ 邀请已结束或已过期"
            if self.web_app is not None:
                await self.web_app.on_invite_changed(old)
            await self.on_wx_conf_invite_changed_voip(old)
            if not old.get("chat_id") or not old.get("msg_id"):
                continue
            text, _ = self._render_invite(old)
            try:
                await self.bot.edit_message(old["chat_id"], old["msg_id"], text, buttons=None,
                                            parse_mode="html", link_preview=False)
            except errors.MessageNotModifiedError:
                pass
            except Exception as e:
                log.info("Could not update conference invitation %s: %s", inv_id, e)

        for inv_id, inv in current.items():
            group_id = inv.get("groupId") or ""
            caller_id = inv.get("callerId") or ""
            if known := self._conf_invites.get(inv_id):
                known["revision"] = inv.get("revision", known.get("revision", 0))
                if inv.get("callType") in ("voice", "video"):
                    known["call_type"] = inv["callType"]
                await self.on_wx_conf_invite_changed_voip(known)
                continue
            if not group_id:
                continue
            thread, caller_name = await self._resolve_call_target(group_id, caller_id, "conference")
            if thread is None:
                continue
            entry = {
                "invitation_id": inv_id,
                "revision": inv.get("revision", 0),
                "call_type": inv.get("callType") or "",
                "group_id": group_id,
                "group_name": thread.get("displayName") or group_id,
                "caller_id": caller_id,
                "caller_name": caller_name,
                "status_text": "🔔 邀请中…",
                "live": True,
                "claimed_by": None,
                "chat_id": None,
                "msg_id": None,
            }
            self._conf_invites[inv_id] = entry
            self.maybe_start_voip_for_conf_invite(entry)
            if _DEFER_CALL_CARD.get():
                self._spawn_bg(self._deliver_conf_invite_card(inv_id, entry, thread))
            else:
                await self._deliver_conf_invite_card(inv_id, entry, thread)

    async def _on_call_reject_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        call_id = self._call_tokens.get(token)
        entry = self._active_calls.get(call_id) if call_id else None
        if not entry or entry["terminal"] or entry["stage"] not in ("pending", "offered"):
            await event.answer("来电已结束或已处理")
            if entry:
                await self._sync_call_msg(entry)
            return
        if entry["rejecting"] or entry.get("answering"):
            await event.answer("正在处理中…")
            return
        sock = self._calls_sock
        if sock is None or sock.closed:
            await event.answer("通话信令未连接，无法拒接", alert=True)
            return
        entry["rejecting"] = True  # before the first await: a double tap must not reject twice
        await event.answer("正在拒接…")
        await self._reject_call(entry)

    async def _on_call_hangup_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        call_id = self._call_tokens.get(token)
        entry = self._active_calls.get(call_id) if call_id else None
        is_voip_call = bool(
            entry and (entry.get("answered_by_voip") or self.has_voip_session(entry["call_id"]))
        )
        if not entry or entry["terminal"] or (not is_voip_call and self.web_app is None):
            await event.answer("通话已结束")
            if entry:
                await self._sync_call_msg(entry)
            return
        await event.answer("正在挂断…")
        if is_voip_call:
            from .voip import VoipCallError

            try:
                await self.voip_hangup(entry)
            except VoipCallError as e:
                await self._report_call_reject_failure(entry, str(e))
            return
        try:
            await self.web_app.hangup(entry)
        except _webapp().CallActionError as e:
            await self._report_call_reject_failure(entry, str(e))

    async def _reject_call(self, entry: dict) -> None:
        """Reject a pending/offered incoming call; failures are reported in the call's Telegram chat."""
        sock = self._calls_sock
        if sock is None or sock.closed:
            entry["rejecting"] = False
            await self._report_call_reject_failure(entry, "通话信令未连接，无法拒接")
            return
        call_id = entry["call_id"]
        entry["rejecting"] = True
        readied = False
        held = False
        try:
            if entry["stage"] == "pending":
                self._reject_ready_holds = getattr(self, "_reject_ready_holds", 0) + 1
                held = True
                entry["offered_event"].clear()
                res = await sock.command({
                    "type": "call.ready",
                    "ready": True,
                    "format": self._calls_audio_format,
                    "scope": {
                        "kind": "offer",
                        "callId": call_id,
                        "expectedRevision": entry["revision"],
                    },
                })
                readied = True
                if res.get("status") == "error":
                    code = res.get("code") or "error"
                    if code == "offer_expired" and entry["stage"] == "pending" and not entry["terminal"]:
                        # Revision may have advanced to preparing; give the socket a moment to deliver call.offered
                        try:
                            await asyncio.wait_for(entry["offered_event"].wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            pass
                    if not (entry["stage"] == "offered" or entry["terminal"]):
                        await self._finish_reject_error(entry, code)
                        return
                if entry["stage"] == "pending" and not entry["terminal"]:
                    try:
                        await asyncio.wait_for(entry["offered_event"].wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        await self._report_call_reject_failure(entry, "等待来电就绪超时")
                        return

            if entry["terminal"] or entry["stage"] != "offered":
                await self._sync_call_msg(entry)
                return

            res = await sock.command({
                "type": "call.reject",
                "callId": call_id,
                "expectedRevision": entry["revision"],
            })
            if res.get("status") == "error" and res.get("code") == "stale" and not entry["terminal"] and entry["stage"] == "offered":
                res = await sock.command({
                    "type": "call.reject",
                    "callId": call_id,
                    "expectedRevision": entry["revision"],
                })
            if res.get("status") in ("accepted", "replayed"):
                entry["rejected_by_tg"] = True
                entry["terminal"] = True
                entry["stage"] = "ended"
                entry["status_text"] = "📵 已在 Telegram 拒接"
                await self._sync_call_msg(entry)
            else:
                await self._finish_reject_error(entry, res.get("code") or "error")
        except (OSError, WeChatError, asyncio.TimeoutError) as e:
            await self._report_call_reject_failure(entry, f"拒接请求失败：{e}")
        finally:
            entry["rejecting"] = False
            if held:
                self._reject_ready_holds = max(0, getattr(self, "_reject_ready_holds", 1) - 1)
            if readied and not sock.closed:
                await self._withdraw_call_readiness()

    async def _finish_reject_error(self, entry: dict, code: str) -> None:
        reasons = {
            "offer_expired": "来电已结束或已过期",
            "stale": "来电状态已变化，请重试",
            "already_claimed": "来电已被其他设备处理",
            "not_owner": "来电已被其他设备接管",
            "busy": "当前有其他未决通话",
            "forbidden": "API Token 缺少 calls 权限",
            "unsupported": "当前 agent-wechat 不支持拒接操作",
            "media_not_ready": "来电尚未准备就绪",
        }
        msg = reasons.get(code, f"拒接失败（{code}）")
        if code in ("offer_expired", "already_claimed", "not_owner"):
            entry["terminal"] = True
            entry["stage"] = "ended"
            entry["status_text"] = f"⚪ {msg}"
            await self._sync_call_msg(entry)
            return
        await self._report_call_reject_failure(entry, msg)

    async def _report_call_reject_failure(self, entry: dict, text: str) -> None:
        if entry.get("chat_id"):
            await self._report(entry["chat_id"], entry.get("msg_id"), text)

    # ---------------------------------------------------------------- outgoing calls (/call)
    def _dial_unavailable(self, thread_id: str) -> str:
        conf = is_group_id(thread_id)
        if thread_id == "filehelper" or thread_id.startswith("gh_"):
            return "文件传输助手和公众号不能接听微信电话。"
        has_web = self.web_app is not None
        has_voip = self.voip_ready
        if not has_web and not has_voip:
            return ("没有配置 Mini App 服务地址（<code>WEB_APP_URL</code>），也未绑定原生 VoIP 话务小号（<code>/voip</code>），无法在 Telegram 打微信电话。"
                    "配置方法见 README「配置 Telegram Mini App 与网页服务」或私聊机器人发送 <code>/voip</code>。")
        if not self.wx_ready:
            return "🔐 微信尚未登录，登录后再打电话。"
        if self._calls_sock is None or self._calls_sock.closed:
            return "通话信令未连接（agent-wechat 通话功能不可用或正在重连），请稍后重试。"
        can_dial = (
            has_voip and (self.voip_can_dial(conf, video=False) or self.voip_can_dial(conf, video=True))
        ) or (not has_voip and has_web and self.web_app.can_dial(conf))
        if not can_dial:
            what = "群语音通话" if conf else "语音通话"
            return f"当前 agent-wechat 不支持发起微信{what}，请检查 daemon 版本或通话能力。"
        return ""

    def _render_dial(self, req: dict) -> tuple[str, list | None]:
        if req.get("kind") == "conference":
            return self._render_group_dial(req)
        text = _card("📞 <b>微信语音通话</b>",
                     [f"呼叫：<b>{_esc(req['name'])}</b>", f"状态：{req['status_text']}"])
        web = self.web_app
        has_voip = self.voip_ready
        if not req["live"] or (web is None and not has_voip):
            return text, None
        rows: list[list] = []
        if has_voip:
            if self.voip_can_dial(False, video=False):
                rows.append([Button.inline("📞 原生语音呼叫", f"voipd:{req['dial_id']}:voice".encode())])
                if self.voip_can_dial(False, video=True):
                    rows.append([Button.inline("📹 原生视频呼叫", f"voipd:{req['dial_id']}:video".encode())])
        elif web is not None:
            if web.can_dial(False, video=True):
                rows.append([Button.url("📞 语音呼叫", web.link(web.token_for_dial(req, video=False)))])
                rows.append([Button.url("📹 视频呼叫", web.link(web.token_for_dial(req, video=True)))])
            else:
                rows.append([Button.url("📞 开始呼叫", web.link(web.token_for_dial(req)))])
        if not rows:
            return text, None
        rows.append([Button.inline("✖️ 取消", f"dialx:{req['dial_id']}".encode())])
        return text, rows

    def _render_group_dial(self, req: dict) -> tuple[str, list | None]:
        selected = req["selected"]
        names = req["names"]
        inviting = bool(req.get("invite_call"))
        video = req.get("call_type") == "video"
        if inviting:
            title = "➕ <b>邀请加入群视频通话</b>" if video else "➕ <b>邀请加入群语音通话</b>"
        else:
            title = "📹 <b>微信群视频通话</b>" if video else "📞 <b>微信群语音通话</b>"
        lines = [f"群：<b>{_esc(req['name'])}</b>"]
        if selected:
            shown = "、".join(_esc(names.get(cid) or cid) for cid in selected[:DIAL_PICK_SHOWN])
            more = f" 等 {len(selected)} 人" if len(selected) > DIAL_PICK_SHOWN else ""
            lines.append(f"邀请（{len(selected)} 人）：{shown}{more}")
        else:
            lines.append("邀请：尚未选择")
        lines.append(f"状态：{req['status_text']}")
        text = _card(title, lines)
        web = self.web_app
        has_voip = self.voip_ready
        if not req["live"] or (web is None and not has_voip and not inviting):
            return text, None
        did = req["dial_id"]
        members = req["members"]
        pages = max(1, -(-len(members) // DIAL_PICK_PAGE))
        page = min(req["page"], pages - 1)
        rows: list[list] = []
        chunk = list(enumerate(members))[page * DIAL_PICK_PAGE:(page + 1) * DIAL_PICK_PAGE]
        chosen = set(selected)
        for i in range(0, len(chunk), 2):
            rows.append([
                Button.inline(f"{'✅' if m['id'] in chosen else '▫️'} {_short(m['label'], 12)}",
                              f"dialp:{did}:t{idx}".encode())
                for idx, m in chunk[i:i + 2]
            ])
        if pages > 1:
            rows.append([Button.inline("◀️", f"dialp:{did}:p{(page - 1) % pages}".encode()),
                         Button.inline(f"{page + 1}/{pages}", f"dialp:{did}:n".encode()),
                         Button.inline("▶️", f"dialp:{did}:p{(page + 1) % pages}".encode())])
        rows.append([Button.inline("☑️ 全选", f"dialp:{did}:a".encode()),
                     Button.inline("🔄 清空", f"dialp:{did}:c".encode())])
        if selected and inviting:
            # The call page / native VoIP session already has the microphone: inviting is a plain command.
            rows.append([Button.inline(f"➕ 发送邀请（{len(selected)} 人）", f"dialp:{did}:go".encode())])
        elif selected:
            if has_voip:
                if self.voip_can_dial(True, video=False):
                    rows.append([Button.inline(f"📞 原生群语音呼叫（{len(selected)} 人）",
                                               f"voipd:{did}:voice".encode())])
                if self.voip_can_dial(True, video=True):
                    rows.append([Button.inline(f"📹 原生群视频呼叫（{len(selected)} 人）",
                                               f"voipd:{did}:video".encode())])
            elif web is not None:
                if web.can_dial(True, video=True):
                    rows.append([Button.url(f"📞 语音呼叫（{len(selected)} 人）",
                                            web.link(web.token_for_dial(req, video=False)))])
                    rows.append([Button.url(f"📹 视频呼叫（{len(selected)} 人）",
                                            web.link(web.token_for_dial(req, video=True)))])
                else:
                    rows.append([Button.url(f"📞 开始呼叫（{len(selected)} 人）", web.link(web.token_for_dial(req)))])
        rows.append([Button.inline("✖️ 取消", f"dialx:{did}".encode())])
        return text, rows

    async def _group_dial_members(self, group_id: str) -> list[dict]:
        if not self._self_wxid:
            await self._resolve_self_wxid()
        members = await self.wx.group_members(group_id)
        out = []
        for m in members:
            cid = m.get("id") or m.get("username")
            if not cid or cid == self._self_wxid or is_group_id(cid):
                continue
            out.append({"id": cid, "label": self._known_remark(cid) or _member_name(m) or cid,
                        "search": " ".join(str(m.get(k) or "") for k in
                                           ("mentionName", "roomDisplayName", "displayName", "nickname",
                                            "alias", "username", "id")).lower()})
        return out

    async def _start_dial(self, chat_id: int, reply_to: int | None, thread_id: str, query: str = "",
                          *, cmd_msg_id: int | None = None) -> None:
        if why := self._dial_unavailable(thread_id):
            await self.bot.send_message(chat_id, why, parse_mode="html", reply_to=reply_to)
            return
        conf = is_group_id(thread_id)
        name = self._link_title(thread_id) or thread_id
        try:
            name = await self._thread_name(thread_id)
        except Exception:
            pass
        req = {
            "dial_id": secrets.token_hex(6),
            "kind": "conference" if conf else "direct",
            "call_type": "voice",
            "contact_id": thread_id,
            "thread_id": thread_id,
            "name": name,
            "chat_id": chat_id,
            "msg_id": None,
            "cmd_msg_id": cmd_msg_id if cmd_msg_id is not None else reply_to,
            "bot_cmd_msg_id": reply_to,
            "status_text": (
                "点击下方按钮，话务小号将立即回拨你的 Telegram，接听即拨出"
                if (self.voip_ready or self.web_app is None)
                else "点击下方按钮，在通话页面授权设备后拨出"
            ),
            "live": True,
            "dialing": False,
            "claimed_by": None,
            "call_id": None,
            "expire_task": None,
        }
        if conf:
            try:
                members = await self._group_dial_members(thread_id)
            except WeChatError as e:
                await self.bot.send_message(chat_id, f"获取群成员失败：{_esc(e.code)}", parse_mode="html",
                                            reply_to=reply_to)
                return
            if not members:
                await self.bot.send_message(chat_id, "没有拿到群成员，无法发起群通话", reply_to=reply_to)
                return
            terms = query.lower().split()
            picked = [m for m in members if any(t in m["search"] for t in terms)] if terms else []
            if terms and not picked:
                await self.bot.send_message(chat_id, f"没有匹配「{_esc(query)}」的群成员", parse_mode="html",
                                            reply_to=reply_to)
                return
            picked = picked[:_max_invitees()]
            ids = {m["id"] for m in picked}
            req.update(
                members=picked + [m for m in members if m["id"] not in ids],  # matches first
                names={m["id"]: m["label"] for m in members},
                selected=[m["id"] for m in picked],
                page=0,
                status_text="勾选要邀请的成员，再点下方呼叫按钮发起",
            )
        for old in list(self._dial_requests.values()):
            if (old["live"] and old["thread_id"] == thread_id and not old.get("dialing")
                    and not old.get("invite_call")):
                await self._close_dial_request(old, "⚪ 已发起新的呼叫，此链接已失效")
        await self._post_dial_request(req, reply_to)

    async def _post_dial_request(self, req: dict, reply_to: int | None) -> None:
        while len(self._dial_requests) > 50:
            evicted = self._dial_requests.pop(next(iter(self._dial_requests)))
            evicted["live"] = False
            evicted_task = evicted.get("expire_task")
            evicted["expire_task"] = None
            if evicted_task is not None and not evicted_task.done() and evicted_task is not asyncio.current_task():
                evicted_task.cancel()
        text, buttons = self._render_dial(req)
        sent = await self.bot.send_message(req["chat_id"], text, parse_mode="html", buttons=buttons,
                                           link_preview=False, reply_to=reply_to)
        req["msg_id"] = sent.id
        req["_last_render"] = self._render_key(text, buttons)
        self._dial_requests[req["dial_id"]] = req
        req["expire_task"] = task = asyncio.create_task(self._expire_dial(req))
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    async def _sync_dial_msg(self, req: dict) -> None:
        if self.web_app is not None:
            await self.web_app.on_dial_changed(req)
        if not req.get("chat_id") or not req.get("msg_id"):
            return
        text, buttons = self._render_dial(req)
        key = self._render_key(text, buttons)
        if req.get("_last_render") == key:
            return
        try:
            await self.bot.edit_message(req["chat_id"], req["msg_id"], text, parse_mode="html", buttons=buttons,
                                        link_preview=False)
            req["_last_render"] = key
        except errors.MessageNotModifiedError:
            req["_last_render"] = key
        except Exception as e:
            log.info("Could not update call request %s: %s", req["dial_id"], e)

    async def _on_dial_pick_callback(self, event, payload: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        dial_id, _, op = payload.partition(":")
        req = self._dial_requests.get(dial_id)
        if req is None or not req["live"] or req.get("kind") != "conference":
            await event.answer("呼叫已开始或已结束")
            return
        if req.get("dialing"):
            await event.answer("正在发起群通话…" if not req.get("invite_call") else "正在发送邀请…")
            return
        if req.get("invite_call"):
            entry = self._active_calls.get(req["invite_call"])
            can_inv = bool(
                entry and (
                    (self.web_app is not None and self.web_app.can_invite(entry))
                    or self.voip_can_invite(entry)
                )
            )
            if not can_inv:
                await event.answer("群通话已结束")
                await self._close_dial_request(req, "⚪ 群通话已结束，无法再邀请")
                return
            if op == "go":
                await self._send_call_invite(event, req, entry)
                return
        selected: list[str] = req["selected"]
        members: list[dict] = req["members"]
        limit = _max_invitees()
        note = None
        if op.startswith("t") and op[1:].isdigit() and int(op[1:]) < len(members):
            cid = members[int(op[1:])]["id"]
            if cid in selected:
                selected.remove(cid)
            elif len(selected) >= limit:
                await event.answer(f"一次最多邀请 {limit} 人", alert=True)
                return
            else:
                selected.append(cid)
        elif op.startswith("p") and op[1:].isdigit():
            req["page"] = int(op[1:])
        elif op == "a":
            chosen = set(selected)
            for m in members:
                if len(selected) >= limit:
                    note = f"一次最多邀请 {limit} 人，已选前 {limit} 人"
                    break
                if m["id"] not in chosen:
                    selected.append(m["id"])
        elif op == "c":
            selected.clear()
        if note:
            await event.answer(note, alert=True)
        else:
            await event.answer()
        await self._sync_dial_msg(req)

    async def _expire_dial(self, req: dict) -> None:
        await asyncio.sleep(_dial_request_ttl())
        while req.get("dialing"):
            await asyncio.sleep(1.0)
        if req["live"] and not req.get("call_id"):
            await self._close_dial_request(
                req,
                "⚪ 邀请列表已过期，可在通话消息上重新点「邀请更多人」"
                if req.get("invite_call") else "⚪ 呼叫链接已过期，请重新发送 /call",
                delete_msgs=True,
            )

    async def _delete_call_cmd_msg(
        self, chat_id: int, cmd_msg_id: int | None, bot_cmd_msg_id: int | None = None,
    ) -> None:
        """Delete the triggering `/call` command message (user client first, bot fallback)."""
        if not isinstance(cmd_msg_id, int):
            return
        user_client = getattr(self, "user", None)
        if not self.bot_only and user_client is not None and hasattr(user_client, "delete_messages"):
            try:
                await user_client.delete_messages(chat_id, [cmd_msg_id])
            except Exception as e:
                log.debug("Could not delete /call command message %s via user client in %s: %s",
                          cmd_msg_id, chat_id, e)
                fallback_cmd = (
                    bot_cmd_msg_id if isinstance(bot_cmd_msg_id, int)
                    else await self._bot_reply_id(chat_id, cmd_msg_id, wait=False)
                )
                if isinstance(fallback_cmd, int):
                    try:
                        await self.bot.delete_messages(chat_id, [fallback_cmd])
                    except Exception as e2:
                        log.debug("Could not delete /call command message %s via bot in %s: %s",
                                  fallback_cmd, chat_id, e2)
        else:
            target_cmd = bot_cmd_msg_id if isinstance(bot_cmd_msg_id, int) else cmd_msg_id
            try:
                await self.bot.delete_messages(chat_id, [target_cmd])
            except Exception as e:
                log.debug("Could not delete /call command message %s via bot in %s: %s",
                          target_cmd, chat_id, e)
        if not self.bot_only and chat_id >= -1000000000000:
            self._user_to_bot_msg.pop((chat_id, cmd_msg_id), None)

    async def _delete_dial_msgs(self, req: dict) -> bool:
        """Delete the triggering `/call` command message and bot dial card; returns True if card deleted."""
        chat_id = req["chat_id"]
        await self._delete_call_cmd_msg(chat_id, req.get("cmd_msg_id"), req.get("bot_cmd_msg_id"))
        req["cmd_msg_id"] = None
        req["bot_cmd_msg_id"] = None

        bot_msg_id = req.get("msg_id")
        if isinstance(bot_msg_id, int):
            try:
                await self.bot.delete_messages(chat_id, [bot_msg_id])
                return True
            except Exception as e:
                log.info("Could not delete cancelled call card %s in %s: %s", bot_msg_id, chat_id, e)
                return False
        return True

    async def _close_dial_request(self, req: dict, status: str, *, delete_msgs: bool = False) -> None:
        req["live"] = False
        req["status_text"] = status
        task = req.get("expire_task")
        req["expire_task"] = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if self.web_app is not None:
            await self.web_app.on_dial_changed(req)
        text, _ = self._render_dial(req)
        req.pop("members", None)
        if names := req.get("names"):
            shown_ids = (req.get("selected") or ())[:DIAL_PICK_SHOWN]
            req["names"] = {cid: names[cid] for cid in shown_ids if cid in names}
        if delete_msgs and await self._delete_dial_msgs(req):
            return
        if not req.get("chat_id") or not req.get("msg_id"):
            return
        try:
            await self.bot.edit_message(req["chat_id"], req["msg_id"], text, parse_mode="html", buttons=None,
                                        link_preview=False)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            log.info("Could not update call request %s: %s", req["dial_id"], e)

    def _finish_dial_request(self, req: dict) -> None:
        """The call was placed: its message and page now follow the call entry."""
        self._dial_requests.pop(req["dial_id"], None)
        task = req.get("expire_task")
        if task is not None and not task.done():
            task.cancel()

    async def _on_dial_cancel_callback(self, event, dial_id: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        req = self._dial_requests.get(dial_id)
        if req is None or not req["live"]:
            await event.answer("呼叫已开始或已结束")
            return
        if req.get("dialing"):
            active_voip = self._active_voip_call
            if active_voip is not None and active_voip.get("dial_req") is req and not active_voip.get("accepted"):
                req["dialing"] = False
                req["voip_callback_ringing"] = False
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
            else:
                await event.answer("正在呼叫，请在通话界面取消")
                return
        await event.answer("已取消")
        await self._close_dial_request(req, "⚪ 已取消", delete_msgs=True)

    # ---------------------------------------------------------------- inviting more people (call.invite)
    async def _on_call_invite_callback(self, event, token: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        call_id = self._call_tokens.get(token)
        entry = self._active_calls.get(call_id) if call_id else None
        web = self.web_app
        can_inv = bool(
            entry and ((web is not None and web.can_invite(entry)) or self.voip_can_invite(entry))
        )
        if not can_inv:
            await event.answer("群通话已结束，或当前 agent-wechat 不支持追加邀请", alert=True)
            if entry:
                await self._sync_call_msg(entry)
            return
        try:
            members = await self._group_dial_members(entry["thread_id"])
        except WeChatError as e:
            await event.answer(f"获取群成员失败：{e.code}", alert=True)
            return
        # Leave out whoever is in the call or still has a pending invitation; failed or left ones can be retried.
        state = {p.get("contactId"): p.get("membership") for p in entry.get("participants") or []}
        failed = entry.get("invite_failed") or {}
        busy = {cid for cid, m in state.items() if m in ("joined", "invited")}
        busy |= {cid for cid in entry.get("invitees") or {} if cid not in failed and state.get(cid) != "left"}
        members = [m for m in members if m["id"] not in busy]
        if not members:
            await event.answer("群里没有可以再邀请的成员了", alert=True)
            return
        for old in list(self._dial_requests.values()):
            if old["live"] and old.get("invite_call") == call_id and not old.get("dialing"):
                await self._close_dial_request(old, "⚪ 已打开新的邀请列表")
        await event.answer()
        req = {
            "dial_id": secrets.token_hex(6),
            "kind": "conference",
            "call_type": entry.get("call_type", "voice"),
            "invite_call": call_id,
            "contact_id": entry["thread_id"],
            "thread_id": entry["thread_id"],
            "name": entry["caller_name"],
            "chat_id": entry["chat_id"],
            "msg_id": None,
            "status_text": "勾选要邀请的成员，再点「发送邀请」",
            "live": True,
            "dialing": False,
            "call_id": None,
            "expire_task": None,
            "members": members,
            "names": {m["id"]: m["label"] for m in members},
            "selected": [],
            "page": 0,
        }
        await self._post_dial_request(req, entry.get("msg_id"))

    async def _send_call_invite(self, event, req: dict, entry: dict) -> None:
        selected = list(req["selected"])
        if not selected:
            await event.answer("还没有选择要邀请的成员")
            return
        req["dialing"] = True  # before the first await: a double tap must not invite twice
        await event.answer("正在发送邀请…")
        if self.voip_can_invite(entry):
            from .voip import VoipCallError

            try:
                await self.voip_invite(entry, selected, req["names"])
            except VoipCallError as e:
                req["dialing"] = False
                await self._report(req["chat_id"], req["msg_id"], f"邀请失败：{e}")
                return
        else:
            try:
                await self.web_app.invite(entry, selected, req["names"])
            except _webapp().CallActionError as e:
                req["dialing"] = False
                await self._report(req["chat_id"], req["msg_id"], f"邀请失败：{e}")
                return
        req["dialing"] = False
        await self._close_dial_request(req, f"✅ 已邀请 {len(selected)} 人，结果见通话消息")

    async def _close_call_invites(self, entry: dict) -> None:
        for req in list(self._dial_requests.values()):
            if req["live"] and req.get("invite_call") == entry["call_id"] and not req.get("dialing"):
                await self._close_dial_request(req, "⚪ 群通话已结束，无法再邀请")
