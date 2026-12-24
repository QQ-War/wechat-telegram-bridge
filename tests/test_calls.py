"""Tests for WeChat incoming/outgoing calls, WebApp Mini App, and call media WebSocket."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from telethon import errors, types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.wechat import WeChatClient
from tests.fakes import (
    ACC,
    FakeBot,
    FakeDaemon,
    FakeUser,
    _CallbackEvent,
    _FakeCallsSocket,
    _FakeMediaSocket,
    _button_texts,
    _button_urls,
    _init_data,
    tg_event,
)


class CallBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                     BridgeConfig(create_interval_seconds=0, sync_avatar=False), Path(self.tmp.name) / "config.toml")
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.owner_id = 999
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_pending_offered_and_one_click_reject_from_pending(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        async def handle_cmd(cmd: dict):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                # Daemon transitions pending offer to offered asynchronously after scoped call.ready
                async def push_offered():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({
                        "type": "call.offered",
                        "offer": {
                            "callId": "call-1",
                            "revision": 3,
                            "kind": "direct",
                            "callType": "video",
                            "callerId": "wxid_alice",
                        },
                    })
                    await self.b.handle_call_event({"type": "call.pending", "offer": None})
                asyncio.create_task(push_offered())
                return {"type": "command.result", "requestId": "req-ready", "status": "accepted"}
            return {"type": "command.result", "requestId": "req-cmd", "status": "accepted"}

        sock.on_command = handle_cmd

        await self.b.handle_call_event({
            "type": "hello",
            "protocolVersion": 3,
            "clientId": "c1",
            "conferenceInvitations": [],
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "currentPendingOffer": {
                "callId": "call-1",
                "revision": 1,
                "kind": "direct",
                "callType": "video",
                "callerId": "wxid_alice",
                "phase": "waiting_for_ready",
            },
        })

        call_msg = self.b.bot.sent[-1]
        self.assertIn("微信视频来电", call_msg.text)
        self.assertIn("Alice", call_msg.text)
        self.assertIn("响铃中", call_msg.text)
        buttons = call_msg.kwargs["buttons"]
        self.assertEqual(len(buttons), 1)
        btn = buttons[0][0]
        cb_data = btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data
        self.assertTrue(cb_data.startswith(b"callrej:"))

        # Unauthorized click is rejected cleanly
        unauth = _CallbackEvent(111, cb_data)
        await self.b.on_bot_callback(unauth)
        self.assertEqual(unauth.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(sock.commands, [])

        # Authorized click sends scoped call.ready -> call.reject(revision=3) -> call.ready(false)
        auth = _CallbackEvent(999, cb_data)
        await self.b.on_bot_callback(auth)
        self.assertEqual([c["type"] for c in sock.commands], ["call.ready", "call.reject", "call.ready"])
        self.assertEqual(sock.commands[0]["scope"], {"kind": "offer", "callId": "call-1", "expectedRevision": 1})
        self.assertEqual(sock.commands[1]["callId"], "call-1")
        self.assertEqual(sock.commands[1]["expectedRevision"], 3)
        self.assertFalse(sock.commands[2]["ready"])

        self.assertIn("已在 Telegram 拒接", call_msg.text)
        self.assertIsNone(call_msg.kwargs["buttons"])

        # Subsequent ended state keeps the rejected status rather than overwriting with missed
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-1", "revision": 5, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "ended", "ownedByThisClient": False},
        })
        self.assertIn("已在 Telegram 拒接", call_msg.text)

    async def test_call_command_needs_call_page(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -700, "Alice")
        self.b.wx_ready = True
        self.assertIsNone(self.b.web_app)
        await self.b.on_tg_message(tg_event(-700, 10, "/call"))
        self.assertIn("WEB_APP_URL", self.b.bot.sent[-1].text)

    async def test_call_lifecycle_updates_and_pending_cancelled(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        # 1) Pending call cancelled before ready/offered
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "c-cancel", "revision": 1, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_bob", "phase": "waiting_for_ready"},
        })
        msg1 = self.b.bot.sent[-1]
        self.assertIn("微信语音来电", msg1.text)
        self.assertIsNotNone(msg1.kwargs["buttons"])
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("已取消", msg1.text)
        self.assertIsNone(msg1.kwargs["buttons"])

        # 2) Direct offered call answered elsewhere -> connected -> ended
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-ans", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_bob"},
        })
        msg2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "c-ans", "revision": 4, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "connected", "ownedByThisClient": False},
        })
        self.assertIn("通话中", msg2.text)
        self.assertIsNone(msg2.kwargs["buttons"])
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "c-ans", "revision": 5, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "ended", "ownedByThisClient": False},
        })
        self.assertIn("通话已结束", msg2.text)

    async def test_incoming_peer_status_left_names_who_ended_the_call(self):
        self.b._calls_sock = _FakeCallsSocket()

        async def offer_and_state(call_id: str, *states: str) -> object:
            await self.b.handle_call_event({"type": "call.offered", "offer": {
                "callId": call_id, "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"}})
            msg = self.b.bot.sent[-1]
            for i, state in enumerate(states):
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": call_id, "revision": i + 2, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": state, "ownedByThisClient": False}})
            return msg

        def left(call_id: str, pid: str = "wxid_bob") -> dict:
            return {"type": "call.peer_status", "callId": call_id, "participantId": pid,
                    "status": {"code": 4, "kind": "left"}}

        # The caller hangs up during the call
        msg = await offer_and_state("c-ps1", "connected")
        await self.b.handle_call_event(left("c-ps1"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps1", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("通话已结束（对方已挂断）", msg.text)

        # The caller gives up before anyone answers
        msg = await offer_and_state("c-ps2")
        await self.b.handle_call_event(left("c-ps2"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps2", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("来电已结束（对方已取消）", msg.text)

        # No peer status (older daemon) or only our own status: the generic text stays
        msg = await offer_and_state("c-ps3", "connected")
        self.b._self_wxid = "wxid_me"
        await self.b.handle_call_event(left("c-ps3", pid="wxid_me"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps3", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("状态：⚪ 通话已结束", msg.text)
        self.assertNotIn("对方已挂断", msg.text)

    async def test_call_card_names_by_remark_and_shows_connect_time(self):
        from bridge import tghtml
        # An older profile: the thread still reports the nickname, the contact record has the remark.
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_contact("wxid_bob", "Bob", remark="林示例", nickname="Bob")
        self.b._calls_sock = _FakeCallsSocket()

        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-rm", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"},
        })
        msg = self.b.bot.sent[-1]
        self.assertIn("<blockquote>来电人：<b>林示例</b>\n状态：🔔 响铃中…</blockquote>", msg.text)
        self.assertIs(msg.kwargs["parse_mode"], tghtml.HTML)
        self.assertEqual(self.b._link_title("wxid_bob"), "林示例")  # the Telegram chat is named by the remark too

        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-rm", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": False}})
        self.assertIn('接通：<tg-time unix="', msg.text)
        text, entities = tghtml.HTML.parse(msg.text)
        dates = [e for e in entities if isinstance(e, types.MessageEntityFormattedDate)]
        self.assertEqual(len(dates), 1)
        self.assertTrue(dates[0].short_time)
        self.assertNotIn("<", text)

        self.b._active_calls["c-rm"]["connected_at"] -= 192
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-rm", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("状态：⚪ 通话已结束\n时长：<b>3:12</b>（<tg-time", msg.text)

    async def test_call_card_drops_date_entity_telegram_refuses(self):
        from bridge import tghtml
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b._calls_sock = _FakeCallsSocket()
        edit = self.b.bot.edit_message

        async def picky_edit(chat, msg_id, text, **kw):
            if kw.get("parse_mode") is tghtml.HTML and "<tg-time" in text:
                raise errors.BadRequestError(None, "ENTITY_BOUNDS_INVALID")
            return await edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = picky_edit
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-old", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"},
        })
        msg = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-old", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": False}})
        self.assertIn("接通：", msg.text)
        self.assertNotIn("<tg-time", msg.text)
        self.assertEqual(msg.kwargs["parse_mode"], "html")
        self.assertFalse(self.b._tg_time_ok)

    async def test_group_sender_named_by_remark_and_follows_changes(self):
        self.daemon.add_thread("room@chatroom", "Team", kind="group")
        self.daemon.group_members["room@chatroom"] = [
            {"id": "wxid_x", "username": "wxid_x", "displayName": "Xavier", "roomDisplayName": "X in group",
             "nickname": "Xavier", "mentionName": "X in group"},
        ]
        self.daemon.add_contact("wxid_x", "Xavier", remark="小夏", nickname="Xavier")
        self.daemon.add_message("gx1", "room@chatroom", "hi", sender="wxid_x")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed", "data": {
            "messageId": "gx1", "threadId": "room@chatroom", "origin": "live", "direction": "incoming"}})
        self.assertIn("<b>小夏</b>", self.b.bot.sent[-1].text)

        self.daemon.contacts["wxid_x"]["remark"] = "夏老师"
        await self.b.handle_event({
            "cursor": "2", "kind": "contact.updated",
            "data": {"contactId": "wxid_x", "origin": "live", "source": "remote_sync"},
        })
        self.daemon.add_message("gx2", "room@chatroom", "again", sender="wxid_x")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed", "data": {
            "messageId": "gx2", "threadId": "room@chatroom", "origin": "live", "direction": "incoming"}})
        self.assertIn("<b>夏老师</b>", self.b.bot.sent[-1].text)

    async def test_conference_invitation_notifies_and_clears(self):
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        await self.b.handle_call_event({
            "type": "conference.invitations",
            "invitations": [{"invitationId": "inv-1", "revision": 1, "groupId": "123@chatroom", "callerId": "wxid_a"}],
        })
        msg = self.b.bot.sent[-1]
        self.assertIn("微信群语音通话邀请", msg.text)
        self.assertIn("Alice in group", msg.text)
        self.assertIn("邀请中", msg.text)
        self.assertIsNone(msg.kwargs.get("buttons"))

        await self.b.handle_call_event({"type": "conference.invitations", "invitations": []})
        self.assertIn("已结束或已过期", msg.text)

    async def test_offered_direct_reject_and_expired_error_and_loop_unavailable(self):
        from bridge.wechat import WeChatError
        self.daemon.add_thread("wxid_alice", "Alice")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        # Direct offered reject with stale retry -> accepted
        sock.responses = [
            {"type": "command.result", "requestId": "r1", "status": "error", "code": "stale"},
            {"type": "command.result", "requestId": "r2", "status": "accepted"},
        ]
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-dir", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_alice"},
        })
        msg = self.b.bot.sent[-1]
        b1 = msg.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, b1.type.data if hasattr(b1, "type") and hasattr(b1.type, "data") else b1.data)
        await self.b.on_bot_callback(cb)
        self.assertEqual([c["type"] for c in sock.commands], ["call.reject", "call.reject"])
        self.assertIn("已在 Telegram 拒接", msg.text)
        self.assertIsNone(msg.kwargs["buttons"])

        # Offered call whose reject returns offer_expired clears button & marks ended
        sock.commands.clear()
        sock.responses = [{"type": "command.result", "requestId": "r3", "status": "error", "code": "offer_expired"}]
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-exp", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_alice"},
        })
        msg_exp = self.b.bot.sent[-1]
        b2 = msg_exp.kwargs["buttons"][0][0]
        cb_exp = _CallbackEvent(999, b2.type.data if hasattr(b2, "type") and hasattr(b2.type, "data") else b2.data)
        await self.b.on_bot_callback(cb_exp)
        self.assertIn("已结束或已过期", msg_exp.text)
        self.assertIsNone(msg_exp.kwargs["buttons"])

        # calls_loop handles 404 unsupported daemon gracefully without crashing
        async def fail_calls():
            raise WeChatError(404, "not_found", False)

        self.b.wx.calls_socket = fail_calls
        self.b._calls_retry_sleep = 60.0
        task = asyncio.create_task(self.b.calls_loop())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_v44_call_record_silence_and_live_card_merging(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -600, "Alice")

        # 1) Standalone missed incoming call record -> forwarded with notification (silent=False)
        self.daemon.add_message(
            "cr_missed", "wxid_alice", "[Voice Call]", type_=50, server="7001",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "10", "kind": "message.committed",
            "data": {"messageId": "cr_missed", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        m_missed = self.b.bot.sent[-1]
        self.assertIn("语音通话", m_missed.text)
        self.assertIn("对方已取消", m_missed.text)
        self.assertFalse(m_missed.kwargs.get("silent"))

        # 2) Standalone already-handled incoming call record -> forwarded silently (silent=True)
        self.daemon.add_message(
            "cr_elsewhere", "wxid_alice", "[Video Call]", type_=50, server="7002",
            summary={"kind": "call", "media": "video", "outcome": "answered_elsewhere", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "11", "kind": "message.committed",
            "data": {"messageId": "cr_elsewhere", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        m_else = self.b.bot.sent[-1]
        self.assertIn("视频通话", m_else.text)
        self.assertIn("已在其他设备接听", m_else.text)
        self.assertTrue(m_else.kwargs.get("silent"))

        # 3) Live incoming call card cleared ambiguously -> merged & upgraded by type-50 record (no duplicate)
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-m1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("来电已取消或已在其他设备处理", card1.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge1", "wxid_alice", "[Voice Call]", type_=50, server="7003",
            summary={"kind": "call", "media": "voice", "outcome": "answered_elsewhere", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "12", "kind": "message.committed",
            "data": {"messageId": "cr_merge1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在其他设备接听", card1.text)
        # Replaying the same committed event stays deduplicated via msgmap
        await self.b.handle_event({
            "cursor": "12", "kind": "message.committed",
            "data": {"messageId": "cr_merge1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 4) Call answered on phone later finishes with duration -> merged into card1 when elapsed matches duration;
        # a subsequent unassociated duration record is forwarded cleanly as a silent duration message
        self.b._active_calls["call-m1"]["terminal_at"] -= 125.0
        self.daemon.add_message(
            "cr_phone_dur", "wxid_alice", "[Voice Call]", type_=50, server="7004",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "13", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 2:05", card1.text)
        # Replaying the duration record stays deduplicated, and a second distinct record is not swallowed
        await self.b.handle_event({
            "cursor": "13", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        self.daemon.add_message(
            "cr_phone_dur_extra", "wxid_alice", "[Voice Call]", type_=50, server="7004b",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "13b", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur_extra", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        m_dur = self.b.bot.sent[-1]
        self.assertIn("通话时长 2:05", m_dur.text)
        self.assertTrue(m_dur.kwargs.get("silent"))

        # 5) Live incoming call explicitly rejected on Telegram -> merged without overwriting explicit TG status
        sock = _FakeCallsSocket()
        sock.responses = [{"type": "command.result", "requestId": "r1", "status": "accepted"}]
        self.b._calls_sock = sock
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-m2", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        btn = card2.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data)
        await self.b.on_bot_callback(cb)
        self.assertIn("已在 Telegram 拒接", card2.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge2", "wxid_alice", "[Voice Call]", type_=50, server="7005", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "declined", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "14", "kind": "message.committed",
            "data": {"messageId": "cr_merge2", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在 Telegram 拒接", card2.text)

        # 6) Connected direct call on Telegram -> matching connected record absorbed without duplicate
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-m3", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-m3", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-m3", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge3", "wxid_alice", "[Voice Call]", type_=50, server="7006",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 42},
        )
        await self.b.handle_event({
            "cursor": "15", "kind": "message.committed",
            "data": {"messageId": "cr_merge3", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

    async def test_connected_call_absorbs_empty_or_unknown_outcome_bubble(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -600, "Alice")

        # 1) Incoming connected call hung up in Telegram -> outcome=None "通话中断" bubble is absorbed
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int1", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        entry1 = self.b._active_calls["call-int1"]
        entry1["hungup_by_tg"] = True
        entry1["status_text"] = "📴 已在 Telegram 挂断"
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int1", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        self.assertIn("已在 Telegram 挂断", card1.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_int_none", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7101",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "20", "kind": "message.committed",
            "data": {"messageId": "cr_int_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在 Telegram 挂断", card1.text)
        self.assertNotIn("通话中断", card1.text)
        # Replaying the same event remains deduplicated via msgmap
        await self.b.handle_event({
            "cursor": "20", "kind": "message.committed",
            "data": {"messageId": "cr_int_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 2) Connected call ended -> outcome="unknown" "通话中断" bubble is also absorbed without altering card
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int2", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int2", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int2", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_int_unk", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7102",
            summary={"kind": "call", "media": "voice", "outcome": "unknown", "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "21", "kind": "message.committed",
            "data": {"messageId": "cr_int_unk", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("通话已结束", card2.text)
        self.assertNotIn("通话中断", card2.text)

        # 3) Outgoing connected call -> matching outgoing outcome=None bubble is absorbed
        out_entry = self.b._new_call_entry(
            "call-out-int", kind="direct", call_type="voice", caller_id="wxid_alice", caller_name="Alice",
            thread_id="wxid_alice", stage="connected", revision=2,
        )
        out_entry.update(direction="outgoing", chat_id=-600, msg_id=9901, was_connected=True,
                         hungup_by_tg=True, status_text="📴 已在 Telegram 挂断")
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-int", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_int", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7103", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "22", "kind": "message.committed",
            "data": {"messageId": "cr_out_int", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertTrue(out_entry.get("_record_merged"))
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_int"))

        # 4) Connected call card does NOT swallow a known unconnected outcome (e.g. a later missed call)
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int3", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int3", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int3", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_after_missed", "wxid_alice", "[Voice Call]", type_=50, server="7104",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "23", "kind": "message.committed",
            "data": {"messageId": "cr_after_missed", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", self.b.bot.sent[-1].text)

        # 5) Newer unconnected call blocks an older unmerged connected call from stealing an outcome-less bubble;
        # and an unconnected card does NOT swallow an outcome-less phone-answered duration bubble
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-unconn-newer", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_newer_cancel", "wxid_alice", "[Voice call]\n对方已取消", type_=50, server="7105",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "对方已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "24", "kind": "message.committed",
            "data": {"messageId": "cr_newer_cancel", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", self.b.bot.sent[-1].text)

        self.daemon.add_message(
            "cr_phone_dur_none", "wxid_alice", "[Voice call]\n通话时长 02:05", type_=50, server="7106",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 02:05", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "25", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 2)
        self.assertIn("通话时长 02:05", self.b.bot.sent[-1].text)

    async def test_phone_answered_call_merges_duration_into_incoming_card(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Incoming video call answered on phone (call.pending -> None), then 7m35s later
        # WeChat commits a type-50 VoIP bubble with outcome=None and displayText="通话时长 07:35".
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-1", "revision": 1, "kind": "direct", "callType": "video", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("来电已取消或已在其他设备处理", card1.text)
        self.b._active_calls["call-phone-1"]["terminal_at"] -= 455.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_vid1", "wxid_alice", "[Video call]\n通话时长 07:35", type_=50, server="7201",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 07:35", "durationSeconds": 455},
        )
        await self.b.handle_event({
            "cursor": "30", "kind": "message.committed",
            "data": {"messageId": "cr_phone_vid1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 07:35", card1.text)
        self.assertNotIn("来电已取消或已在其他设备处理", card1.text)
        # Replaying the same event stays deduplicated
        await self.b.handle_event({
            "cursor": "30", "kind": "message.committed",
            "data": {"messageId": "cr_phone_vid1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 2) Long call (>1h) where summary omits durationSeconds and only carries displayText,
        # and video offer was switched to voice on phone -> still merges cleanly
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-2", "revision": 1, "kind": "direct", "callType": "video", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.b._active_calls["call-phone-2"]["terminal_at"] -= 3915.0  # 1:05:10 + 5s sync latency

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_long", "wxid_alice", "[Voice call]\n通话时长 01:05:10", type_=50, server="7202",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 01:05:10", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "31", "kind": "message.committed",
            "data": {"messageId": "cr_phone_long", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 01:05:10", card2.text)

        # 3) Mismatched elapsed time (stale card from 10 minutes ago vs 30s call) -> NOT absorbed
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-stale", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_stale = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.b._active_calls["call-phone-stale"]["terminal_at"] -= 600.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_mismatch", "wxid_alice", "[Voice call]\n通话时长 00:30", type_=50, server="7203",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:30", "durationSeconds": 30},
        )
        await self.b.handle_event({
            "cursor": "32", "kind": "message.committed",
            "data": {"messageId": "cr_phone_mismatch", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("通话时长 00:30", self.b.bot.sent[-1].text)
        self.assertIn("来电已取消或已在其他设备处理", card_stale.text)

        # 4) Peer-canceled incoming card (peer_status="left") -> NOT overwritten by a duration bubble
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-peerleft", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_left = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.peer_status",
            "callId": "call-phone-peerleft",
            "participantId": "wxid_alice",
            "status": {"kind": "left"},
        })
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("对方已取消", card_left.text)
        self.b._active_calls["call-phone-peerleft"]["terminal_at"] -= 25.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_left", "wxid_alice", "[Voice call]\n通话时长 00:25", type_=50, server="7204",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:25", "durationSeconds": 25},
        )
        await self.b.handle_event({
            "cursor": "33", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_left", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", card_left.text)
        self.assertNotIn("已在其他设备接听", card_left.text)

        # 5) Card explicitly rejected on Telegram -> NOT overwritten by a duration bubble
        sock = _FakeCallsSocket()
        sock.responses = [{"type": "command.result", "requestId": "r-rej", "status": "accepted"}]
        self.b._calls_sock = sock
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-phone-rej", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_rej = self.b.bot.sent[-1]
        btn = card_rej.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data)
        await self.b.on_bot_callback(cb)
        self.assertIn("已在 Telegram 拒接", card_rej.text)
        self.b._active_calls["call-phone-rej"]["terminal_at"] -= 20.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_rej", "wxid_alice", "[Voice call]\n通话时长 00:20", type_=50, server="7205",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:20", "durationSeconds": 20},
        )
        await self.b.handle_event({
            "cursor": "34", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_rej", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("已在 Telegram 拒接", card_rej.text)

        # 6) Card that already absorbed a non-answered_elsewhere outcome (canceled_by_peer) -> NOT overwritten
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-canceled", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_can = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.daemon.add_message(
            "cr_can_first", "wxid_alice", "[Voice call]", type_=50, server="7206",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "35", "kind": "message.committed",
            "data": {"messageId": "cr_can_first", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertIn("对方已取消", card_can.text)
        self.b._active_calls["call-phone-canceled"]["terminal_at"] -= 15.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_can", "wxid_alice", "[Voice call]\n通话时长 00:15", type_=50, server="7207",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:15", "durationSeconds": 15},
        )
        await self.b.handle_event({
            "cursor": "36", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_can", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", card_can.text)

    async def test_outgoing_unconnected_call_absorbs_empty_or_unknown_outcome_bubble(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Outgoing video call canceled in Telegram -> modern server VoIP bubble with outcome=None
        # and displayText="已取消" is absorbed without forwarding a duplicate mobile message
        entry1 = self.b._new_call_entry(
            "call-out-can-1", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry1.update(
            direction="outgoing", chat_id=-600, msg_id=9911,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-1", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_card1 = self.b.user.sent[-1]
        self.assertIn("已在 Telegram 取消呼叫", user_card1.text)

        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_can_none", "wxid_alice", "[Video call]\n已取消", type_=50, server="7301", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "40", "kind": "message.committed",
            "data": {"messageId": "cr_out_can_none", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertIn("已在 Telegram 取消呼叫", user_card1.text)
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_can_none"))

        # 2) Race: message.committed arrives after hungup_by_tg=True but BEFORE call.state(ended)
        entry2 = self.b._new_call_entry(
            "call-out-can-race", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry2.update(
            direction="outgoing", chat_id=-600, msg_id=9912,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_can_race", "wxid_alice", "[Video call]\n已取消", type_=50, server="7302", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": "unknown", "displayText": "已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "41", "kind": "message.committed",
            "data": {"messageId": "cr_out_can_race", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_can_race"))

        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-race", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_card2 = self.b.user.sent[-1]
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        self.assertEqual(
            self.b.store.tg_for_wx("wxid_alice", "cr_out_can_race", "7302", side="user", tg_chat=-600),
            (-600, user_card2.id),
        )

        # 3) Peer-declined outgoing call with outcome=None upgrades the vague status on the user card in place
        entry3 = self.b._new_call_entry(
            "call-out-rej", kind="direct", call_type="voice", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry3.update(direction="outgoing", chat_id=-600, msg_id=9913)
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-rej", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        user_card3 = self.b.user.sent[-1]
        self.assertIn("呼叫未接通", user_card3.text)

        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_rej_none", "wxid_alice", "[Voice call]\n对方已拒绝", type_=50, server="7303", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "对方已拒绝", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "42", "kind": "message.committed",
            "data": {"messageId": "cr_out_rej_none", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertIn("⚪ 对方已拒绝", user_card3.text)

        # 4) Canceled outgoing TG card does NOT swallow a later connected mobile call with positive duration
        entry4 = self.b._new_call_entry(
            "call-out-can-4", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry4.update(
            direction="outgoing", chat_id=-600, msg_id=9914,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-4", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_before = len(self.b.user.sent)
        bot_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_out_phone_dur", "wxid_alice", "[Video call]\n通话时长 00:15", type_=50, server="7304", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 00:15", "durationSeconds": 15},
        )
        await self.b.handle_event({
            "cursor": "43", "kind": "message.committed",
            "data": {"messageId": "cr_out_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.user.sent) + len(self.b.bot.sent), user_before + bot_before + 1)

    async def test_mobile_outgoing_call_record_sent_as_user_card(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Mobile-initiated video call ended with duration -> right-aligned user card matching TG call card
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_vid", "wxid_alice", "[Video call]\n通话时长 27:35", type_=50, server="7401",
            direction="outgoing", createdAt="2026-12-21T14:41:00Z",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 27:35", "durationSeconds": 1655},
        )
        await self.b.handle_event({
            "cursor": "50", "kind": "message.committed",
            "data": {"messageId": "cr_mob_vid", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        m1 = self.b.user.sent[-1]
        self.assertEqual(m1.chat, -600)
        self.assertIn("📹 <b>微信视频通话</b>", m1.text)
        self.assertIn("呼叫：<b>宝子</b>", m1.text)
        self.assertIn("状态：⚪ 通话已结束（手机端）", m1.text)
        self.assertIn("时长：<b>27:35</b>", m1.text)
        self.assertIn("接通）", m1.text)
        self.assertEqual(
            self.b.store.tg_for_wx("wxid_alice", "cr_mob_vid", "7401", side="user", tg_chat=-600),
            (-600, m1.id),
        )

        # 2) Mobile-initiated canceled voice call -> right-aligned user card with canceled status and no duration
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_can", "wxid_alice", "[Voice call]\n已取消", type_=50, server="7402",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "canceled", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "51", "kind": "message.committed",
            "data": {"messageId": "cr_mob_can", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        m2 = self.b.user.sent[-1]
        self.assertIn("📞 <b>微信语音通话</b>", m2.text)
        self.assertIn("呼叫：<b>宝子</b>", m2.text)
        self.assertIn("状态：⚪ 已取消（手机端）", m2.text)
        self.assertNotIn("时长：", m2.text)

        # 3) Mobile-initiated unanswered call -> right-aligned user card with peer status
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_noans", "wxid_alice", "[Voice call]", type_=50, server="7403",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "not_answered_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "52", "kind": "message.committed",
            "data": {"messageId": "cr_mob_noans", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        self.assertIn("状态：⚪ 对方无应答", self.b.user.sent[-1].text)

        # 4) Incoming-only outcome with direction="outgoing" (e.g. declined an incoming call on phone)
        # stays on the bot/left side rather than being mislabeled as an outgoing "呼叫：" card
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_inc_declined", "wxid_alice", "[Voice call]", type_=50, server="7404",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "declined", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "53", "kind": "message.committed",
            "data": {"messageId": "cr_mob_inc_declined", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertEqual(len(self.b.bot.sent), bot_before + 1)
        self.assertIn("已拒绝", self.b.bot.sent[-1].text)

        # 5) bot_only mode falls back to the bot/left message cleanly
        self.b.bot_only = True
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_botonly", "wxid_alice", "[Video call]\n通话时长 01:05", type_=50, server="7405",
            direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": "connected", "durationSeconds": 65},
        )
        await self.b.handle_event({
            "cursor": "54", "kind": "message.committed",
            "data": {"messageId": "cr_mob_botonly", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertEqual(len(self.b.bot.sent), bot_before + 1)
        self.assertIn("通话时长 1:05", self.b.bot.sent[-1].text)

    async def test_calls_websocket_handshake_ping_pong_and_commands(self):
        import base64
        import hashlib
        import struct

        received_client_msgs: list[dict] = []
        pong_received = asyncio.Event()

        def ws_frame(opcode: int, payload: bytes) -> bytes:
            head = bytearray([0x80 | opcode])
            n = len(payload)
            if n < 126:
                head.append(n)
            else:
                head.append(126)
                head.extend(struct.pack("!H", n))
            return bytes(head) + payload

        async def read_client_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
            try:
                hdr = await reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            mask = await reader.readexactly(4) if masked else b""
            data = await reader.readexactly(length) if length else b""
            if masked and data:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            return opcode, data

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                req = await reader.readuntil(b"\r\n\r\n")
                lines = req.decode("latin-1").split("\r\n")
                hdrs = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, _, v in [ln.partition(":")]}
                if "forbidden" in lines[0]:
                    body = b'{"error":{"code":"forbidden"}}'
                    writer.write(
                        f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                    )
                    await writer.drain()
                    return
                accept = base64.b64encode(
                    hashlib.sha1((hdrs["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                writer.write((
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode())
                await writer.drain()

                op, hello_bytes = await read_client_frame(reader)
                self.assertEqual(op, 0x1)
                received_client_msgs.append(json.loads(hello_bytes))
                writer.write(ws_frame(0x1, json.dumps({
                    "type": "hello",
                    "protocolVersion": 3,
                    "clientId": "c-ws",
                    "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                }).encode()))
                # Send Ping immediately followed by an offered call
                writer.write(ws_frame(0x9, b"hb"))
                writer.write(ws_frame(0x1, json.dumps({
                    "type": "call.offered",
                    "offer": {"callId": "ws-call", "revision": 3, "kind": "direct",
                              "callType": "voice", "callerId": "wxid_bob"},
                }).encode()))
                await writer.drain()

                while (frame := await read_client_frame(reader)) is not None:
                    fop, fdata = frame
                    if fop == 0x8:
                        break
                    if fop == 0xA:
                        if fdata == b"hb":
                            pong_received.set()
                        continue
                    if fop == 0x1:
                        msg = json.loads(fdata)
                        received_client_msgs.append(msg)
                        if msg.get("type") == "call.reject":
                            writer.write(ws_frame(0x1, json.dumps({
                                "type": "command.result",
                                "requestId": msg["requestId"],
                                "status": "accepted",
                            }).encode()))
                            await writer.drain()
                            writer.write(ws_frame(0x8, b"\x03\xe8"))
                            await writer.drain()
                            break
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            wx = WeChatClient(f"http://127.0.0.1:{port}", "secret-token", ACC)
            try:
                sock, hello = await wx.calls_socket()
                self.assertEqual(hello["protocolVersion"], 3)
                self.assertEqual(received_client_msgs[0]["supportedProtocolVersions"], [3, 4])
                events_iter = sock.events()
                ev = await anext(events_iter)
                self.assertEqual(ev["type"], "call.offered")
                await asyncio.wait_for(pong_received.wait(), timeout=2.0)
                res = await sock.command({"type": "call.reject", "callId": "ws-call", "expectedRevision": 3})
                self.assertEqual(res["status"], "accepted")
                # Close frame from server terminates sock.events() cleanly
                rest = [e async for e in events_iter]
                self.assertEqual(rest, [])
                await sock.close()
                self.assertEqual([m["type"] for m in received_client_msgs], ["call.hello", "call.reject"])
            finally:
                await wx.close()

            # 403 forbidden error parsing
            wx_bad = WeChatClient(f"http://127.0.0.1:{port}", "secret-token", "forbidden")
            try:
                from bridge.wechat import WeChatError
                with self.assertRaises(WeChatError) as ctx:
                    await wx_bad.calls_socket()
                self.assertEqual((ctx.exception.status, ctx.exception.code), (403, "forbidden"))
            finally:
                await wx_bad.close()
        finally:
            server.close()
            await server.wait_closed()


class CallWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import aiohttp
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
                     BridgeConfig(create_interval_seconds=0, sync_avatar=False,
                                  web_app_url="http://127.0.0.1/wxcall", web_app_listen="127.0.0.1:0"),
                     Path(self.tmp.name) / "config.toml")
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.owner_id = 999
        await self.b.wx.resolve_account()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        self.media = _FakeMediaSocket()
        self.media_calls: list[tuple[str, str, str]] = []

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            self.media_calls.append((call_id, client_id, owner_token))
            return self.media, {"type": "media.ready", "protocolVersion": 3,
                                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                                "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                                                   "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}]}

        self.b.wx.call_media = call_media
        await self.b.web_app.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-1", "conferenceInvitations": [],
            "capabilities": {"directAudio": True, "conferenceJoin": True, "conferenceAudio": True},
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
        })

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _page(self, token: str, init_data: str = ""):
        ws = await self.http.ws_connect(self.base + "/ws")
        await ws.send_json({"type": "auth", "token": token, "initData": init_data})
        return ws

    async def _next(self, ws, mtype: str = "state", pred=lambda m: True, timeout: float = 2.0) -> dict:
        import aiohttp
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    raise AssertionError("page socket closed")
                continue
            m = json.loads(msg.data)
            if m.get("type") == mtype and pred(m):
                return m

    async def _until(self, cond, timeout: float = 2.0):
        for _ in range(int(timeout / 0.01)):
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met")

    def test_verify_init_data(self):
        from bridge.webapp import verify_init_data
        good = _init_data("123:abc", 999)
        self.assertEqual(verify_init_data(good, "123:abc"), 999)
        self.assertIsNone(verify_init_data(good, "123:other"))
        self.assertIsNone(verify_init_data(good.replace("999", "998"), "123:abc"))
        self.assertIsNone(verify_init_data(_init_data("123:abc", 999, auth_date=1000), "123:abc"))
        self.assertIsNone(verify_init_data("", "123:abc"))
        self.assertIsNone(verify_init_data("hash=abc&hash=def", "123:abc"))

    async def test_page_served_under_prefix(self):
        async with self.http.get(self.base + "/call/sometoken") as r:
            self.assertEqual(r.status, 200)
            body = await r.text()
            self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("registerProcessor('bridge-io'", body)
        self.assertIn('"base": "/wxcall"', body)
        self.assertNotIn("__CFG__", body)
        self.assertNotIn("__WORKLET__", body)

    async def test_answer_pending_call_relay_audio_mute_and_hangup(self):
        import aiohttp
        import struct
        from bridge.wechat import WXCM_KIND_PCM_S16LE, decode_wxcm_frame
        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                async def offered():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.offered", "offer": {
                        "callId": "call-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "callerId": "wxid_alice"}})
                asyncio.create_task(offered())
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "call-1", "revision": 4, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "call-1", "ownerToken": "own-1"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.pending", "offer": {
            "callId": "call-1", "revision": 1, "kind": "direct", "callType": "voice",
            "callerId": "wxid_alice", "phase": "waiting_for_ready"}})
        msg = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(msg), ["📞 接听", "📵 拒接"])
        self.assertEqual([len(row) for row in msg.kwargs["buttons"]], [1, 1])  # stacked, full width
        url = _button_urls(msg)[0]
        self.assertTrue(url.startswith("http://127.0.0.1/wxcall/call/"))
        token = url.rsplit("/", 1)[1]

        # A Mini App opened by somebody else is refused even with the right link
        intruder = await self._page(token, _init_data("123:abc", 111))
        fatal = await self._next(intruder, "fatal")
        self.assertIn("本人", fatal["message"])
        await intruder.close()

        ws = await self._page(token, _init_data("123:abc", 999))
        st = await self._next(ws)
        self.assertEqual((st["phase"], st["name"], st["answerable"]), ("ringing", "Alice", True))

        await ws.send_json({"type": "answer"})
        await ws.send_json({"type": "answer"})  # double tap: ignored without an error on the page
        seen = []
        while True:
            m = json.loads((await asyncio.wait_for(ws.receive(), timeout=2)).data)
            seen.append(m["type"])
            if m["type"] == "state" and m["phase"] == "active":
                st = m
                break
        self.assertNotIn("error", seen)
        self.assertTrue(st["mine"])
        self.assertEqual(st["rate"], 16000)
        self.assertEqual([c["type"] for c in self.sock.commands[:2]], ["call.ready", "call.answer"])
        self.assertEqual(self.sock.commands[0]["scope"], {"kind": "offer", "callId": "call-1", "expectedRevision": 1})
        self.assertEqual(self.sock.commands[1]["expectedRevision"], 3)
        self.assertEqual(self.media_calls, [("call-1", "ctl-1", "own-1")])
        self.assertEqual(self.media.sent[0], {"type": "track.start", "trackId": 1, "generation": 1})
        self.assertIn("通话中（Telegram 接听）", msg.text)
        self.assertEqual(_button_texts(msg), ["🎧 通话界面", "📴 挂断"])

        # page -> WeChat (WXCM v3 binary frame)
        pcm = struct.pack("<4h", 1, -1, 32767, -32768)
        await ws.send_bytes(pcm)
        await self._until(lambda: len(self.media.sent_bytes) >= 1)
        chunk = decode_wxcm_frame(self.media.sent_bytes[0])
        assert chunk is not None
        self.assertEqual((chunk["kind"], chunk["trackId"], chunk["generation"]), (WXCM_KIND_PCM_S16LE, 1, 1))
        self.assertEqual(chunk["payload"], pcm)

        # WeChat -> page: track id header + PCM
        self.media.queue.put_nowait({"type": "audio.chunk", "trackId": 2, "generation": 1, "sequence": 1,
                                     "timestampMicros": 0, "pcm": b"\x01\x00\x02\x00"})
        got = None
        while got is None:
            m = await asyncio.wait_for(ws.receive(), timeout=2)
            if m.type == aiohttp.WSMsgType.BINARY:
                got = m.data
        self.assertEqual(got, struct.pack("<I", 2) + b"\x01\x00\x02\x00")
        sess = self.b.web_app.sessions["call-1"]  # flow counters behind the "no sound" log lines
        self.assertEqual((sess.rx_chunks, sess.rx_to_page, sess.tx_chunks), (1, 1, 1))

        # mute -> call.mute; the daemon then moves the send track to a new generation
        await ws.send_json({"type": "mute", "muted": True})
        st = await self._next(ws, pred=lambda m: m.get("muted"))
        self.assertEqual(self.sock.commands[-1], {"type": "call.mute", "callId": "call-1", "muted": True})
        await self.b.handle_call_event({"type": "track.updated", "callId": "call-1", "track": {
            "media": "audio", "id": 1, "generation": 2, "direction": "send",
            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}})
        self.assertEqual(self.media.sent[-1], {"type": "track.start", "trackId": 1, "generation": 2})
        n_chunks = len(self.media.sent_bytes)
        await ws.send_bytes(pcm)  # muted: dropped
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.media.sent_bytes), n_chunks)

        # hang up from the page
        await ws.send_json({"type": "hangup"})
        await self._until(lambda: self.sock.commands[-1]["type"] == "call.hangup")
        self.assertEqual(self.sock.commands[-1]["expectedRevision"], 4)
        await self._until(lambda: "已在 Telegram 挂断" in msg.text)
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "call-1", "revision": 6, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
        st = await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertIn("已在 Telegram 挂断", msg.text)
        self.assertIsNone(msg.kwargs["buttons"])
        self.assertTrue(self.media.closed)
        # readiness advertised for the pending offer is withdrawn once the call is over
        self.assertEqual(self.sock.commands[-1]["type"], "call.ready")
        self.assertFalse(self.sock.commands[-1]["ready"])
        self.assertFalse(self.b.web_app.has_session("call-1"))
        await ws.close()

    async def test_unknown_token_video_call_and_answered_elsewhere(self):
        ws = await self._page("nope-not-a-token")
        fatal = await self._next(ws, "fatal")
        self.assertIn("失效", fatal["message"])
        await ws.close()

        self.daemon.add_thread("wxid_bob", "Bob")
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-1", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_bob"}})
        self.assertEqual(_button_texts(self.b.bot.sent[-1]), ["📵 拒接"])  # video cannot be answered

        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "v-2", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"}})
        msg = self.b.bot.sent[-1]
        token = _button_urls(msg)[0].rsplit("/", 1)[1]
        ws = await self._page(token)  # plain browser: the link alone authorises
        self.assertEqual((await self._next(ws))["phase"], "ringing")
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "v-2", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": False}})
        st = await self._next(ws, pred=lambda m: m["phase"] != "ringing")
        self.assertEqual(st["phase"], "elsewhere")
        await ws.send_json({"type": "answer"})
        err = await self._next(ws, "error")
        self.assertIn("已在其他设备处理", err["message"])
        self.assertEqual(self.sock.commands, [])
        await ws.close()

    async def test_reject_from_page(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "r-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"}})
        msg = self.b.bot.sent[-1]
        ws = await self._page(_button_urls(msg)[0].rsplit("/", 1)[1])
        await self._next(ws)
        await ws.send_json({"type": "reject"})
        st = await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertIn("已在 Telegram 拒接", st["status"])
        self.assertEqual([c["type"] for c in self.sock.commands], ["call.reject"])
        self.assertIn("已在 Telegram 拒接", msg.text)
        await ws.close()

    async def test_join_group_call_and_auto_hangup_when_page_closes(self):
        from bridge.webapp import calls as callweb
        self.daemon.add_thread("123@chatroom", "Team", kind="group")

        async def on_cmd(cmd):
            if cmd["type"] == "call.join":
                # The daemon reports the new call before the command result reaches us
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "conf-1", "revision": 2, "kind": "conference", "callType": "voice",
                    "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                    "groupId": "123@chatroom", "participants": []}})
                return {"type": "command.result", "status": "accepted", "callId": "conf-1", "ownerToken": "own-c"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [
            {"invitationId": "inv-1", "revision": 4, "groupId": "123@chatroom", "callerId": "wxid_a"}]})
        msg = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(msg), ["📞 加入"])
        token = _button_urls(msg)[0].rsplit("/", 1)[1]

        ws = await self._page(token)
        st = await self._next(ws)
        self.assertEqual((st["phase"], st["joinable"], st["name"]), ("invite", True, "Team"))
        await ws.send_json({"type": "join"})
        st = await self._next(ws, pred=lambda m: m["phase"] == "active")
        self.assertTrue(st["mine"])
        self.assertEqual([c["type"] for c in self.sock.commands[:2]], ["call.ready", "call.join"])
        self.assertEqual(self.sock.commands[0]["scope"], {"kind": "outgoing"})
        self.assertEqual(self.sock.commands[1]["invitationRevision"], 4)
        self.assertEqual(self.media_calls, [("conf-1", "ctl-1", "own-c")])
        self.assertIn("微信群语音通话", msg.text)
        self.assertIn("通话中（Telegram 接听）", msg.text)
        self.assertEqual(_button_texts(msg), ["🎧 通话界面", "📴 挂断"])

        # The invitation disappears once joined: the message keeps showing the call
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": []})
        self.assertIn("通话中", msg.text)

        # Closing the page hangs up after the grace period
        callweb.DETACH_GRACE_SECONDS, saved = 0.05, callweb.DETACH_GRACE_SECONDS
        try:
            await ws.close()
            await self._until(lambda: self.sock.commands[-1]["type"] == "call.hangup")
        finally:
            callweb.DETACH_GRACE_SECONDS = saved
        self.assertEqual(self.sock.commands[-1]["callId"], "conf-1")
        await self._until(lambda: "自动挂断" in msg.text)

    async def test_reconnecting_page_takes_over_within_grace(self):
        from bridge.webapp import calls as callweb
        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                return {"type": "command.result", "status": "accepted", "callId": "c-9", "ownerToken": "own-9"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "c-9", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        await self._next(ws)
        await ws.send_json({"type": "answer"})
        st = await self._next(ws, pred=lambda m: m["phase"] == "connecting")
        self.assertTrue(st["mine"])
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-9", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
        await self._next(ws, pred=lambda m: m["phase"] == "active")

        callweb.DETACH_GRACE_SECONDS, saved = 0.3, callweb.DETACH_GRACE_SECONDS
        try:
            await ws.close()
            ws2 = await self._page(token)
            st = await self._next(ws2)
            self.assertEqual((st["phase"], st["mine"]), ("active", False))
            await ws2.send_json({"type": "attach"})
            st = await self._next(ws2, pred=lambda m: m["mine"])
            await asyncio.sleep(0.4)
        finally:
            callweb.DETACH_GRACE_SECONDS = saved
        self.assertNotIn("call.hangup", [c["type"] for c in self.sock.commands])
        self.assertTrue(self.b.web_app.has_session("c-9"))
        await ws2.close()

    # ---------------------------------------------------------------- outgoing calls
    def _link_alice(self) -> int:
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -700, "Alice")
        self.b.wx_ready = True
        return -700

    def _on_dial(self, call_id: str, *states: str):
        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                # The daemon reports the new call before the command result reaches us
                for i, state in enumerate(states):
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": call_id, "revision": i + 1, "kind": "direct", "callType": "voice",
                        "direction": "outgoing", "state": state, "ownedByThisClient": True}})
                return {"type": "command.result", "status": "accepted", "callId": call_id, "ownerToken": "own-" + call_id}
            return None
        self.sock.on_command = on_cmd

    async def _call_card(self, chat: int):
        await self.b.on_tg_message(tg_event(chat, 10, "/call"))
        msg = self.b.bot.sent[-1]
        return msg, _button_urls(msg)[0].rsplit("/", 1)[1]

    async def test_dial_ring_and_cancel_from_page(self):
        chat = self._link_alice()
        self._on_dial("out-1", "dialing")
        msg, token = await self._call_card(chat)
        self.assertIn("微信语音通话", msg.text)
        self.assertIn("呼叫：<b>Alice</b>", msg.text)
        self.assertEqual(_button_texts(msg), ["📞 开始呼叫", "✖️ 取消"])
        self.assertEqual(self.sock.commands, [])  # nothing is dialled until the page asks for it

        ws = await self._page(token, _init_data("123:abc", 999))
        st = await self._next(ws)
        self.assertEqual((st["phase"], st["dialable"], st["name"], st["title"]), ("dial", True, "Alice", "微信语音通话"))
        await ws.send_json({"type": "dial"})
        await ws.send_json({"type": "dial"})  # double tap: dialled once
        st = await self._next(ws, pred=lambda m: m["phase"] == "calling")
        self.assertTrue(st["mine"])
        self.assertEqual([c["type"] for c in self.sock.commands], ["call.ready", "call.dial"])
        self.assertEqual(self.sock.commands[0]["scope"], {"kind": "outgoing"})
        self.assertEqual(self.sock.commands[1]["target"], {"kind": "direct", "contactId": "wxid_alice"})
        self.assertEqual(self.sock.commands[1]["callType"], "voice")
        await self._until(lambda: "正在呼叫" in msg.text)
        self.assertEqual(_button_texts(msg), ["🎧 通话界面", "📴 取消呼叫"])
        self.assertEqual(_button_urls(msg)[0].rsplit("/", 1)[1], token)  # same link keeps working

        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-1", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ringing", "ownedByThisClient": True}})
        self.assertIn("对方响铃中", msg.text)

        await ws.send_json({"type": "hangup"})
        await self._until(lambda: self.sock.commands[-1]["type"] == "call.cancel")
        self.assertEqual(self.sock.commands[-1]["expectedRevision"], 2)
        await self._until(lambda: "已在 Telegram 取消呼叫" in msg.text)
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-1", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertEqual(self.b.user.deleted[user_del_before:], [10])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [msg.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        user_rec = self.b.user.sent[-1]
        self.assertEqual(user_rec.chat, chat)
        self.assertIn("微信语音通话", user_rec.text)
        self.assertIn("呼叫：<b>Alice</b>", user_rec.text)
        self.assertIn("已在 Telegram 取消呼叫", user_rec.text)
        self.assertNotIn("buttons", user_rec.kwargs)
        self.assertEqual(self.media_calls, [])
        self.assertFalse(self.sock.commands[-1]["ready"])  # readiness withdrawn
        await ws.close()

    async def test_dial_connects_relays_audio_and_hangs_up(self):
        chat = self._link_alice()
        self._on_dial("out-2", "dialing", "ringing")
        msg, token = await self._call_card(chat)
        ws = await self._page(token)
        await self._next(ws)
        await ws.send_json({"type": "dial"})
        await self._next(ws, pred=lambda m: m["phase"] == "calling")
        await self._until(lambda: "对方响铃中" in msg.text)  # state that arrived before the command result

        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-2", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "connected", "ownedByThisClient": True}})
        st = await self._next(ws, pred=lambda m: m["phase"] == "active")
        self.assertTrue(st["mine"])
        self.assertEqual(self.media_calls, [("out-2", "ctl-1", "own-out-2")])
        self.assertIn("通话中（Telegram 发起）", msg.text)
        self.assertEqual(_button_texts(msg), ["🎧 通话界面", "📴 挂断"])

        await self.b.on_bot_callback(_CallbackEvent(999, f"callhup:{self.b._active_calls['out-2']['token']}".encode()))
        self.assertEqual(self.sock.commands[-1]["type"], "call.hangup")
        self.assertIn("已在 Telegram 挂断", msg.text)
        await ws.close()

    async def test_dial_peer_status_rings_and_rejects(self):
        chat = self._link_alice()
        self._on_dial("out-ps", "dialing", "ringing")
        msg, token = await self._call_card(chat)
        ws = await self._page(token)
        await self._next(ws)
        await ws.send_json({"type": "dial"})
        await self._next(ws, pred=lambda m: m["phase"] == "calling")
        await self._until(lambda: "对方响铃中" in msg.text)

        ps = {"type": "call.peer_status", "callId": "out-ps", "participantId": "wxid_alice"}
        await self.b.handle_call_event({**ps, "status": {"code": 3, "kind": "acknowledged"}})
        self.assertIn("对方手机已响铃", msg.text)
        st = await self._next(ws, pred=lambda m: "对方手机已响铃" in m["status"])
        self.assertEqual(st["phase"], "calling")
        # A later call.state revision keeps the more precise ringing text
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-ps", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ringing", "ownedByThisClient": True}})
        self.assertIn("对方手机已响铃", msg.text)

        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event({**ps, "status": {"code": 5, "kind": "rejected"}})
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-ps", "revision": 4, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        st = await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertIn("对方已拒绝", st["status"])
        self.assertEqual(self.b.user.deleted[user_del_before:], [10])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [msg.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        user_rec = self.b.user.sent[-1]
        self.assertIn("呼叫未接通（对方已拒绝）", user_rec.text)
        # Events after the call ended change nothing
        await self.b.handle_call_event({**ps, "status": {"code": 4, "kind": "left"}})
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertIn("呼叫未接通（对方已拒绝）", user_rec.text)
        await ws.close()

    async def test_dial_unanswered_busy_cancel_and_expiry(self):
        from bridge.webapp import calls as callweb
        chat = self._link_alice()

        # The other side never picks up
        self._on_dial("out-3", "dialing", "ringing", "ended")
        msg, token = await self._call_card(chat)
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        ws = await self._page(token)
        await self._next(ws)
        await ws.send_json({"type": "dial"})
        st = await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertIn("呼叫未接通", st["status"])
        await self._until(lambda: len(self.b.user.sent) > user_sent_before)
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertIn("呼叫未接通", self.b.user.sent[-1].text)
        self.assertEqual(self.b.user.deleted[user_del_before:], [10])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [msg.id])
        await ws.close()

        # Busy: the error is shown and the card stays usable
        async def busy(cmd):
            if cmd["type"] == "call.dial":
                return {"type": "command.result", "status": "error", "code": "busy"}
            return None
        self.sock.on_command = busy
        self.sock.commands.clear()
        msg, token = await self._call_card(chat)
        ws = await self._page(token)
        await self._next(ws)
        await ws.send_json({"type": "dial"})
        err = await self._next(ws, "error")
        self.assertIn("其他未结束的通话", err["message"])
        self.assertEqual([c["type"] for c in self.sock.commands], ["call.ready", "call.dial", "call.ready"])
        self.assertFalse(self.sock.commands[-1]["ready"])
        self.assertEqual(_button_texts(msg), ["📞 开始呼叫", "✖️ 取消"])

        # Cancel button on the card: only the owner; deletes both `/call` and the bot card while ending the page
        data = next(d for row in msg.kwargs["buttons"] for b in row
                    if (d := getattr(getattr(b, "type", None), "data", None) or getattr(b, "data", None)))
        self.assertTrue(data.startswith(b"dialx:"))
        intruder = _CallbackEvent(111, data)
        await self.b.on_bot_callback(intruder)
        self.assertEqual(intruder.answers, [("只有桥接账号本人可以操作", True)])
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.on_bot_callback(_CallbackEvent(999, data))
        self.assertEqual(self.b.user.deleted[user_del_before:], [10])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [msg.id])
        st = await self._next(ws, pred=lambda m: m["phase"] == "ended")
        self.assertIn("已取消", st["status"])
        await ws.send_json({"type": "dial"})
        err = await self._next(ws, "error")
        self.assertIn("已取消或已过期", err["message"])
        await ws.close()

        # A new /call retires the previous live card; an unused card expires and deletes both `/call` and card
        callweb.DIAL_REQUEST_TTL, saved = 0.5, callweb.DIAL_REQUEST_TTL
        try:
            first, _ = await self._call_card(chat)
            user_del_before = len(self.b.user.deleted)
            bot_del_before = len(self.b.bot.deleted)
            second, second_tok = await self._call_card(chat)
            self.assertIn("此链接已失效", first.text)
            self.assertIsNone(first.kwargs["buttons"])
            ws_exp = await self._page(second_tok)
            await self._next(ws_exp)
            await self._until(lambda: second.id in self.b.bot.deleted[bot_del_before:])
            self.assertIn(10, self.b.user.deleted[user_del_before:])
            st_exp = await self._next(ws_exp, pred=lambda m: m["phase"] == "ended")
            self.assertIn("已过期", st_exp["status"])
            await ws_exp.close()
        finally:
            callweb.DIAL_REQUEST_TTL = saved

    def _team(self) -> int:
        self.b._calls_caps = {**self.b._calls_caps, "conferenceCreate": True}
        self.b.wx_ready = True
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.b.store.link("123@chatroom", -900, "Team")
        self.daemon.group_members["123@chatroom"] = (
            [{"id": "wxid_me", "displayName": "Me"},
             {"id": "wxid_a", "displayName": "Alice"},
             {"id": "wxid_b", "displayName": "Bob", "alias": "bobby"},
             {"id": "wxid_c", "displayName": "Carol"}]
            + [{"id": f"wxid_m{i:02}", "displayName": f"Member {i:02}"} for i in range(1, 12)])
        return -900

    async def _press(self, msg, label: str, user: int = 999):
        data = next(d for row in msg.kwargs["buttons"] for b in row if label in b.text
                    and (d := getattr(getattr(b, "type", None), "data", None) or getattr(b, "data", None)))
        ev = _CallbackEvent(user, data)
        await self.b.on_bot_callback(ev)
        return ev

    async def test_group_dial_member_picker_and_call(self):
        chat = self._team()
        # Our own WeChat ID is learned from GET /profile when opening the group dial picker, and left out of the picker
        self.daemon.self_wxid = "wxid_me"

        await self.b.on_tg_message(tg_event(chat, 10, "/call bobby"))
        self.assertEqual(self.b._self_wxid, "wxid_me")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_me")
        msg = self.b.bot.sent[-1]
        self.assertIn("微信群语音通话", msg.text)
        self.assertIn("群：<b>Team</b>", msg.text)
        self.assertIn("邀请（1 人）：Bob", msg.text)
        texts = _button_texts(msg)
        self.assertEqual(texts[:2], ["✅ Bob", "▫️ Alice"])  # matches first, ticked
        self.assertNotIn("▫️ Me", texts)
        self.assertIn("1/2", texts)
        self.assertIn("📞 开始呼叫（1 人）", texts)
        token = _button_urls(msg)[0].rsplit("/", 1)[1]

        intruder = await self._press(msg, "Alice", user=111)
        self.assertEqual(intruder.answers, [("只有桥接账号本人可以操作", True)])
        await self._press(msg, "Alice")
        self.assertIn("邀请（2 人）：Bob、Alice", msg.text)
        await self._press(msg, "▶️")
        self.assertIn("2/2", _button_texts(msg))
        self.assertIn("▫️ Member 11", _button_texts(msg))
        await self._press(msg, "◀️")

        ws = await self._page(token)
        st = await self._next(ws)
        self.assertEqual((st["phase"], st["group"], st["dialable"], st["status"], st["title"]),
                         ("dial", True, True, "将邀请 2 人", "微信群语音通话"))
        await self._press(msg, "清空")
        self.assertNotIn("开始呼叫", " ".join(_button_texts(msg)))
        st = await self._next(ws, pred=lambda m: not m["dialable"])
        await self._press(msg, "全选")
        self.assertIn("邀请（14 人）", msg.text)
        await self._press(msg, "清空")
        await self._press(msg, "Bob")
        await self._press(msg, "Alice")
        st = await self._next(ws, pred=lambda m: m["status"] == "将邀请 2 人")

        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                await self.b.handle_call_event({"type": "call.invitation_result", "callId": "conf-o",
                                                "requestId": cmd.get("requestId", "r"), "results": [
                    {"contactId": "wxid_b", "status": "submitted", "verificationRequired": False},
                    {"contactId": "wxid_a", "status": "rejected", "verificationRequired": False}]})
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "conf-o", "revision": 2, "kind": "conference", "callType": "voice",
                    "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                    "groupId": "123@chatroom", "participants": [
                        {"participantId": "p1", "contactId": "wxid_b", "membership": "joined"},
                        {"participantId": "p2", "contactId": "wxid_a", "membership": "invited"}]}})
                return {"type": "command.result", "status": "accepted", "callId": "conf-o", "ownerToken": "own-c"}
            return None
        self.sock.on_command = on_cmd
        await ws.send_json({"type": "dial"})
        st = await self._next(ws, pred=lambda m: m["phase"] == "active")
        self.assertTrue(st["mine"])
        self.assertTrue(st["group"])
        dial = next(c for c in self.sock.commands if c["type"] == "call.dial")
        self.assertEqual(dial["target"], {"kind": "conference", "groupId": "123@chatroom",
                                          "invitees": ["wxid_b", "wxid_a"]})
        self.assertEqual(self.media_calls, [("conf-o", "ctl-1", "own-c")])
        await self._until(lambda: "群通话中（Telegram 发起）" in msg.text)
        self.assertIn("邀请（2 人）：Bob、Alice", msg.text)
        self.assertIn("已加入：1 人", msg.text)
        self.assertIn("邀请异常：Alice（被拒绝）", msg.text)
        self.assertEqual(_button_texts(msg), ["🎧 通话界面", "📴 挂断"])

        await ws.send_json({"type": "hangup"})
        await self._until(lambda: self.sock.commands[-1]["type"] == "call.hangup")  # leave, not cancel
        await ws.close()

    async def test_group_call_invites_more_members(self):
        chat = self._team()
        self.b._calls_caps = {**self.b._calls_caps, "conferenceInvite": True}
        self.b._self_wxid = "wxid_me"
        await self.b.on_tg_message(tg_event(chat, 10, "/call bobby"))
        card = self.b.bot.sent[-1]
        token = _button_urls(card)[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        await self._next(ws)

        def state(rev, st, participants):
            return {"type": "call.state", "call": {
                "callId": "conf-i", "revision": rev, "kind": "conference", "callType": "voice",
                "direction": "outgoing", "state": st, "ownedByThisClient": True, "groupId": "123@chatroom",
                "participants": participants}}

        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                await self.b.handle_call_event(state(1, "connected", [
                    {"participantId": "p1", "contactId": "wxid_b", "membership": "joined"}]))
                return {"type": "command.result", "status": "accepted", "callId": "conf-i", "ownerToken": "own-i"}
            if cmd["type"] == "call.invite":
                return {"type": "command.result", "status": "accepted", "callId": "conf-i"}
            return None
        self.sock.on_command = on_cmd
        await ws.send_json({"type": "dial"})
        await self._next(ws, pred=lambda m: m["phase"] == "active")
        await self._until(lambda: "群通话中（Telegram 发起）" in card.text)
        self.assertEqual(_button_texts(card), ["🎧 通话界面", "➕ 邀请更多人", "📴 挂断"])

        intruder = await self._press(card, "邀请更多人", user=111)
        self.assertEqual(intruder.answers, [("只有桥接账号本人可以操作", True)])
        await self._press(card, "邀请更多人")
        picker = self.b.bot.sent[-1]
        self.assertIsNot(picker, card)
        self.assertEqual(picker.kwargs.get("reply_to"), card.id)
        self.assertIn("邀请加入群语音通话", picker.text)
        self.assertIn("邀请：尚未选择", picker.text)
        texts = _button_texts(picker)
        self.assertNotIn("▫️ Bob", texts)  # already in the call
        self.assertNotIn("▫️ Me", texts)
        self.assertIn("▫️ Alice", texts)
        self.assertNotIn("发送邀请", " ".join(texts))
        await self._press(picker, "Alice")
        await self._press(picker, "Carol")
        self.assertIn("➕ 发送邀请（2 人）", _button_texts(picker))

        await self._press(picker, "发送邀请")
        invite = self.sock.commands[-1]
        self.assertEqual(invite, {**invite, "type": "call.invite", "callId": "conf-i",
                                  "contactIds": ["wxid_a", "wxid_c"]})
        self.assertIn("已邀请 2 人", picker.text)
        self.assertIsNone(picker.kwargs["buttons"])
        self.assertIn("邀请（3 人）：Bob、Alice、Carol", card.text)

        await self.b.handle_call_event({"type": "call.invitation_result", "callId": "conf-i", "results": [
            {"contactId": "wxid_a", "status": "submitted", "verificationRequired": False},
            {"contactId": "wxid_c", "status": "submitted", "verificationRequired": True}]})
        self.assertIn("邀请异常：Carol（需要验证）", card.text)

        # A pending invitation is left out of the next list; a failed one can be retried
        await self._press(card, "邀请更多人")
        picker = self.b.bot.sent[-1]
        texts = _button_texts(picker)
        self.assertNotIn("▫️ Alice", texts)
        self.assertIn("▫️ Carol", texts)

        async def refuse(cmd):
            if cmd["type"] == "call.invite":
                return {"type": "command.result", "status": "error", "code": "not_owner"}
            return None
        self.sock.on_command = refuse
        await self._press(picker, "Carol")
        await self._press(picker, "发送邀请")
        self.assertIn("邀请失败", self.b.bot.sent[-1].text)
        self.assertIn("➕ 发送邀请（1 人）", _button_texts(picker))  # still usable

        # The call ends: the open list closes, `/call` & bot card are removed, and user posts the final record
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event(state(2, "ended", []))
        await self._until(lambda: picker.kwargs["buttons"] is None)
        self.assertIn("群通话已结束", picker.text)
        await self._until(lambda: len(self.b.user.sent) > user_sent_before)
        self.assertEqual(self.b.user.deleted[user_del_before:], [10])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card.id])
        group_rec = self.b.user.sent[-1]
        self.assertEqual(group_rec.chat, chat)
        self.assertIn("微信群语音通话", group_rec.text)
        self.assertIn("群：<b>Team</b>", group_rec.text)
        self.assertIn("邀请（3 人）：Bob、Alice、Carol", group_rec.text)
        self.assertIn("通话已结束", group_rec.text)
        await ws.close()

    async def test_group_dial_no_match_and_empty(self):
        chat = self._team()
        await self.b.on_tg_message(tg_event(chat, 10, "/call nobody"))
        self.assertIn("没有匹配「nobody」的群成员", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(chat, 11, "/call"))
        msg = self.b.bot.sent[-1]
        self.assertIn("邀请：尚未选择", msg.text)
        self.assertNotIn("开始呼叫", " ".join(_button_texts(msg)))
        self.daemon.group_members["123@chatroom"] = []
        await self.b.on_tg_message(tg_event(chat, 12, "/call"))
        self.assertIn("没有拿到群成员", self.b.bot.sent[-1].text)

    async def test_call_command_refused_when_unavailable(self):
        chat = self._link_alice()
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.b.store.link("123@chatroom", -701, "Team")
        await self.b.on_tg_message(tg_event(-701, 10, "/call"))
        self.assertIn("不支持发起微信群语音通话", self.b.bot.sent[-1].text)  # no conferenceCreate

        self.daemon.add_thread("filehelper", "文件传输助手")
        self.b.store.link("filehelper", -702, "文件传输助手")
        await self.b.on_tg_message(tg_event(-702, 10, "/call"))
        self.assertIn("文件传输助手和公众号不能接听微信电话", self.b.bot.sent[-1].text)

        self.b._calls_caps = {}
        await self.b.on_tg_message(tg_event(chat, 11, "/call"))
        self.assertIn("不支持发起微信语音通话", self.b.bot.sent[-1].text)

        self.b._calls_caps = {"directAudio": True}
        self.b._calls_sock = None
        await self.b.on_tg_message(tg_event(chat, 12, "/call"))
        self.assertIn("通话信令未连接", self.b.bot.sent[-1].text)

        self.b._calls_sock = self.sock
        self.b.wx_ready = False
        await self.b.on_tg_message(tg_event(chat, 13, "/call"))
        self.assertIn("微信尚未登录", self.b.bot.sent[-1].text)
        self.assertEqual(self.sock.commands, [])
        self.assertEqual(self.b._dial_requests, {})

    async def test_dial_cancel_deletes_command_and_card_across_modes_and_invite_picker(self):
        # 1) Direct /call cancel removes both `/call` command and bot card.
        chat = self._link_alice()
        self.b._calls_caps = {
            **self.b._calls_caps,
            "directVideo": True, "conferenceCreate": True, "conferenceVideo": True, "conferenceInvite": True,
        }
        await self.b.on_tg_message(tg_event(chat, 30, "/call"))
        card = self.b.bot.sent[-1]
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self._press(card, "取消")
        self.assertEqual(self.b.user.deleted[user_del_before:], [30])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card.id])

        # 2) Group /call picker cancel removes both `/call` command and picker card.
        team_chat = self._team()
        await self.b.on_tg_message(tg_event(team_chat, 31, "/call"))
        picker = self.b.bot.sent[-1]
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self._press(picker, "取消")
        self.assertEqual(self.b.user.deleted[user_del_before:], [31])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [picker.id])

        # 3) Userbot command delete failure falls back to bot deletion using bot-side cmd ID.
        self.b._record_user_bot_pair(chat, 32, 432)
        await self.b.on_tg_message(tg_event(chat, 32, "/call"))
        card_fb = self.b.bot.sent[-1]
        orig_user_del = self.b.user.delete_messages

        async def fail_user_del(c, ids):
            raise RuntimeError("user delete failed")

        self.b.user.delete_messages = fail_user_del
        bot_del_before = len(self.b.bot.deleted)
        await self._press(card_fb, "取消")
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [432, card_fb.id])
        self.b.user.delete_messages = orig_user_del

        # 4) Bot-only mode deletes both `/call` command and bot card via bot.
        self.b.bot_only = True
        await self.b.on_tg_message(tg_event(chat, 33, "/call"))
        card_bot = self.b.bot.sent[-1]
        bot_del_before = len(self.b.bot.deleted)
        await self._press(card_bot, "取消")
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [33, card_bot.id])
        self.b.bot_only = False

        # 5) Cancelling an in-call invite picker deletes ONLY the invite picker card, not the active call card.
        await self.b.on_tg_message(tg_event(team_chat, 35, "/call bobby"))
        call_card = self.b.bot.sent[-1]
        call_token = _button_urls(call_card)[0].rsplit("/", 1)[1]
        ws = await self._page(call_token)
        await self._next(ws)

        async def on_conf_cmd(cmd):
            if cmd["type"] == "call.dial":
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "conf-inv-1", "revision": 1, "kind": "conference", "callType": "voice",
                    "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                    "groupId": "123@chatroom",
                    "participants": [{"participantId": "p1", "contactId": "wxid_b", "membership": "joined"}],
                }})
                return {"type": "command.result", "status": "accepted", "callId": "conf-inv-1", "ownerToken": "own-1"}
            return None

        self.sock.on_command = on_conf_cmd
        await ws.send_json({"type": "dial"})
        await self._next(ws, pred=lambda m: m["phase"] == "active")
        await self._until(lambda: "群通话中（Telegram 发起）" in call_card.text)
        await self._press(call_card, "邀请更多人")
        inv_picker = self.b.bot.sent[-1]
        self.assertNotEqual(inv_picker.id, call_card.id)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self._press(inv_picker, "取消")
        self.assertEqual(self.b.user.deleted[user_del_before:], [])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [inv_picker.id])
        self.assertNotIn(call_card.id, self.b.bot.deleted)
        await ws.close()

        # 6) Bot card delete failure falls back to editing card text to `已取消` without buttons.
        await self.b.on_tg_message(tg_event(chat, 34, "/call"))
        card_err = self.b.bot.sent[-1]
        orig_bot_del = self.b.bot.delete_messages

        async def fail_bot_del(c, ids):
            raise RuntimeError("bot delete failed")

        self.b.bot.delete_messages = fail_bot_del
        await self._press(card_err, "取消")
        self.assertIn("已取消", card_err.text)
        self.assertIsNone(card_err.kwargs["buttons"])
        self.b.bot.delete_messages = orig_bot_del

    async def test_outgoing_call_end_deletes_command_and_reposts_as_user(self):
        from bridge import tghtml

        chat = self._link_alice()
        self.b._calls_caps = {
            **self.b._calls_caps,
            "directVideo": True, "conferenceCreate": True, "conferenceVideo": True,
        }

        async def _dial_call(chat_id: int, cmd_id: int, cmd_text: str, call_id: str, *,
                             call_type: str = "voice", connected: bool = True,
                             kind: str = "direct", group_id: str | None = None,
                             topic: int | None = None):
            from tests.fakes import forum_event

            async def on_cmd(cmd):
                if cmd["type"] == "call.dial":
                    call_payload = {
                        "callId": call_id, "revision": 1, "kind": kind, "callType": call_type,
                        "direction": "outgoing", "state": "connected" if connected else "ringing",
                        "ownedByThisClient": True,
                    }
                    if group_id:
                        call_payload["groupId"] = group_id
                        call_payload["participants"] = []
                    await self.b.handle_call_event({"type": "call.state", "call": call_payload})
                    return {"type": "command.result", "status": "accepted", "callId": call_id,
                            "ownerToken": "own-" + call_id}
                return None

            self.sock.on_command = on_cmd
            ev = forum_event(chat_id, cmd_id, cmd_text, topic=topic) if topic is not None else tg_event(chat_id, cmd_id, cmd_text)
            await self.b.on_tg_message(ev)
            card = self.b.bot.sent[-1]
            urls = _button_urls(card)
            token = urls[1 if call_type == "video" and len(urls) > 1 else 0].rsplit("/", 1)[1]
            ws = await self._page(token)
            await self._next(ws)
            await ws.send_json({"type": "dial"})
            await self._next(ws, pred=lambda m: m["phase"] == ("active" if connected else "calling"))
            return card, ws

        # 1) Direct video /call connects, hangs up, ends via `ending` -> `ended`:
        # deletes `/call` and bot card, reposts once as user with duration, silent=outgoing_silent,
        # and suppresses both concurrent and late UpdateNewMessage self-echoes (even with `<Alice>`).
        self.daemon.threads["wxid_alice"]["displayName"] = "<Alice>"
        self.b.cfg.bridge.outgoing_silent = True
        self.daemon.sends.clear()
        card1, ws1 = await _dial_call(chat, 40, "/call", "out-v1", call_type="video", connected=True)
        self.b._active_calls["out-v1"]["connected_at"] -= 65
        await self.b.on_bot_callback(_CallbackEvent(999, f"callhup:{self.b._active_calls['out-v1']['token']}".encode()))

        concurrent_echoes: list[int] = []

        async def _concurrent_echo(sent):
            # Simulate Telethon UpdateNewMessage delivering parsed plain text before send_message returns
            plain, _ = tghtml.HTML.parse(sent.text)
            concurrent_echoes.append(sent.id)
            await self.b.on_tg_message(tg_event(sent.chat, sent.id, plain))

        self.b.user.on_send = _concurrent_echo
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        try:
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-v1", "revision": 2, "kind": "direct", "callType": "video",
                "direction": "outgoing", "state": "ending", "ownedByThisClient": True}})
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-v1", "revision": 3, "kind": "direct", "callType": "video",
                "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        finally:
            self.b.user.on_send = None
        await ws1.close()

        self.assertEqual(self.b.user.deleted[user_del_before:], [40])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card1.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        rec1 = self.b.user.sent[-1]
        self.assertEqual(rec1.chat, chat)
        self.assertTrue(rec1.kwargs.get("silent"))
        self.assertFalse(rec1.kwargs.get("link_preview"))
        self.assertIn("📹 <b>微信视频通话</b>", rec1.text)
        self.assertIn("呼叫：<b>&lt;Alice&gt;</b>", rec1.text)
        self.assertIn("已在 Telegram 挂断", rec1.text)
        self.assertIn("时长：<b>1:05</b>", rec1.text)
        self.assertIn("<tg-time ", rec1.text)
        self.assertEqual(concurrent_echoes, [rec1.id])
        # Late UpdateNewMessage with the same message ID is also ignored
        plain1, _ = tghtml.HTML.parse(rec1.text)
        await self.b.on_tg_message(tg_event(chat, rec1.id, plain1))
        self.assertEqual(self.daemon.sends, [])
        self.daemon.threads["wxid_alice"]["displayName"] = "Alice"
        self.b.cfg.bridge.outgoing_silent = False

        # 2) Basic group: user command delete fails -> falls back to bot deletion with bot-side cmd ID,
        # while the final call record is still posted by user and old bot card is deleted.
        self.b._record_user_bot_pair(chat, 41, 441)
        card2, ws2 = await _dial_call(chat, 41, f"/call@{self.b.bot_me.username}", "out-fb-del", connected=False)
        orig_user_del = self.b.user.delete_messages

        async def fail_user_del(c, ids):
            raise RuntimeError("user delete failed")

        self.b.user.delete_messages = fail_user_del
        user_sent_before = len(self.b.user.sent)
        bot_del_before = len(self.b.bot.deleted)
        try:
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-fb-del", "revision": 2, "kind": "direct", "callType": "voice",
                "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        finally:
            self.b.user.delete_messages = orig_user_del
        await ws2.close()
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [441, card2.id])
        self.assertIn("呼叫未接通", self.b.user.sent[-1].text)

        # 3) Forum topics mode: reposted user call record targets the thread's topic via reply_to.
        forum_id = -1009000000009
        topic_id = 777
        self.b.topics = True
        self.b.forum_chat = forum_id
        self.b.store.link_topic("wxid_alice", forum_id, topic_id, "Alice")
        card3, ws3 = await _dial_call(forum_id, 42, "/call", "out-topic", connected=False, topic=topic_id)
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-topic", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        await ws3.close()
        self.assertEqual(self.b.user.deleted[user_del_before:], [42])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card3.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertEqual(self.b.user.sent[-1].chat, forum_id)
        self.assertEqual(self.b.user.sent[-1].kwargs.get("reply_to"), topic_id)
        self.b.store.unlink_topic("wxid_alice")
        self.b.topics = False
        self.b.forum_chat = None

        # 4) Bot-only mode: `/call` command is deleted via bot, while the final record stays on the bot card.
        self.b.bot_only = True
        card4, ws4 = await _dial_call(chat, 43, "/call", "out-botonly", connected=False)
        user_sent_before = len(self.b.user.sent)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "out-botonly", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        await ws4.close()
        self.b.bot_only = False
        self.assertEqual(len(self.b.user.sent), user_sent_before)
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [43])
        self.assertNotIn(card4.id, self.b.bot.deleted)
        self.assertIn("呼叫未接通", card4.text)
        self.assertIsNone(card4.kwargs["buttons"])

        # 5) User send failure falls back to editing the bot card without deleting it (command still removed).
        card5, ws5 = await _dial_call(chat, 44, "/call", "out-send-err", connected=False)
        orig_user_send = self.b.user.send_message

        async def fail_user_send(*args, **kw):
            raise RuntimeError("user send failed")

        self.b.user.send_message = fail_user_send
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        try:
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-send-err", "revision": 2, "kind": "direct", "callType": "voice",
                "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        finally:
            self.b.user.send_message = orig_user_send
        await ws5.close()
        self.assertEqual(self.b.user.deleted[user_del_before:], [44])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [])
        self.assertIn("呼叫未接通", card5.text)
        self.assertIsNone(card5.kwargs["buttons"])

        # 6) Bot card delete failure after user repost still leaves user record and strips bot buttons.
        card6, ws6 = await _dial_call(chat, 45, "/call", "out-botdel-err", connected=False)
        orig_bot_del = self.b.bot.delete_messages

        async def fail_bot_del(c, ids):
            raise RuntimeError("bot delete failed")

        self.b.bot.delete_messages = fail_bot_del
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        try:
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-botdel-err", "revision": 2, "kind": "direct", "callType": "voice",
                "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        finally:
            self.b.bot.delete_messages = orig_bot_del
        await ws6.close()
        self.assertEqual(self.b.user.deleted[user_del_before:], [45])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertIsNone(card6.kwargs["buttons"])

        # 7) Calls WebSocket reconnect `hello` dropping an active outgoing call also cleans up & reposts as user.
        card7, ws7 = await _dial_call(chat, 46, "/call", "out-hello-reset", connected=True)
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self.b.handle_call_event({"type": "hello", "clientId": "ctl-2"})
        await ws7.close()
        self.assertEqual(self.b.user.deleted[user_del_before:], [46])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card7.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        self.assertIn("通话已结束", self.b.user.sent[-1].text)

        # 8) Incoming call ending stays on the bot card (never reposted by user).
        user_sent_before = len(self.b.user.sent)
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "in-stay-1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        in_card = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "in-stay-1", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertEqual(len(self.b.user.sent), user_sent_before)
        self.assertNotIn(in_card.id, self.b.bot.deleted)
        self.assertIn("来电已结束", in_card.text)
        self.assertIsNone(in_card.kwargs["buttons"])

    async def test_v45_state_exposes_direction_and_participant_status(self):
        # 1) Direct dial token reports direction="outgoing"
        chat = self._link_alice()
        _, dial_tok = await self._call_card(chat)
        st_dial = self.b.web_app._state(dial_tok, None)
        self.assertEqual(st_dial["phase"], "dial")
        self.assertEqual(st_dial["direction"], "outgoing")

        # 2) Conference invite token reports direction="incoming"
        self.daemon.add_thread("123@chatroom", "产品群", kind="group")
        self.b.store.link("123@chatroom", -702, "👥 产品群")
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [
            {"invitationId": "inv-dir-1", "revision": 1, "groupId": "123@chatroom", "callerId": "wxid_alice"},
        ]})
        inv_tok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        st_inv = self.b.web_app._state(inv_tok, None)
        self.assertEqual(st_inv["phase"], "invite")
        self.assertEqual(st_inv["direction"], "incoming")

        # 3) Outgoing conference call exposes direction="outgoing" and participant status/membership
        self.b._self_wxid = "wxid_me"
        entry = self.b._new_call_entry(
            "conf-dir-1", kind="conference", call_type="voice", caller_id="wxid_me",
            caller_name="产品群", thread_id="123@chatroom", stage="ringing", revision=1,
        )
        entry["direction"] = "outgoing"
        entry["participants"] = [
            {"participantId": "1", "contactId": "wxid_me", "membership": "joined", "status": {"kind": "joined"}},
            {"participantId": "2", "contactId": "wxid_alice", "membership": "invited", "status": {"kind": "acknowledged"}},
            {"participantId": "3", "contactId": "wxid_bob", "membership": "left", "status": {"kind": "rejected"}},
        ]
        tok = self.b.web_app.token_for_call(entry)
        st_conf = self.b.web_app._state(tok, None)
        self.assertEqual(st_conf["direction"], "outgoing")
        by_cid = {p["contactId"]: p for p in st_conf["participants"]}
        self.assertEqual((by_cid["wxid_me"]["self"], by_cid["wxid_me"]["joined"]), (True, True))
        self.assertEqual((by_cid["wxid_alice"]["membership"], by_cid["wxid_alice"]["status"]), ("invited", "acknowledged"))
        self.assertEqual((by_cid["wxid_bob"]["membership"], by_cid["wxid_bob"]["status"]), ("left", "rejected"))


class CallMediaSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_media_attach_and_audio_roundtrip(self):
        from aiohttp import WSMsgType, web
        from bridge.wechat import (
            WXCM_KIND_PCM_S16LE,
            WeChatError,
            decode_wxcm_frame,
            encode_wxcm_frame,
        )
        seen: list[dict] = []
        auth: list[str] = []

        async def media(request):
            auth.append(request.headers.get("Authorization", ""))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            attach = await ws.receive_json()
            seen.append(attach)
            if request.match_info["call"] == "v2-call":
                await ws.send_json({"type": "media.ready", "protocolVersion": 2, "sendTracks": [], "receiveTracks": []})
                await ws.close()
                return ws
            if attach.get("ownerToken") != "own-1":
                await ws.send_json({"type": "call.error", "code": "not_owner"})
                await ws.close()
                return ws
            await ws.send_json({"type": "media.ready", "protocolVersion": 3,
                                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                                "receiveTracks": []})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    seen.append(json.loads(msg.data))
                elif msg.type == WSMsgType.BINARY:
                    frame = decode_wxcm_frame(msg.data)
                    assert frame is not None
                    await ws.send_bytes(encode_wxcm_frame(
                        2, 1, frame["payload"], kind=WXCM_KIND_PCM_S16LE, sequence=1, timestamp_micros=0,
                    ))
                    await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/{call}/media", media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        wx = WeChatClient(f"http://127.0.0.1:{port}", "tok", "acc1")
        try:
            sock, ready = await wx.call_media("c1", "ctl-1", "own-1")
            self.assertEqual(ready["sendTracks"][0]["id"], 1)
            await sock.send_json({"type": "track.start", "trackId": 1, "generation": 1})
            pcm = bytes(range(256)) * 5  # > 125 bytes: exercises the 16-bit length + masking paths
            await sock.send_bytes(encode_wxcm_frame(1, 1, pcm, sequence=1, timestamp_micros=0))
            events = [ev async for ev in sock.events()]
            await sock.close()
            self.assertEqual(auth[0], "Bearer tok")
            self.assertEqual(seen[0], {"type": "media.attach", "supportedProtocolVersions": [3, 4],
                                       "clientId": "ctl-1", "ownerToken": "own-1"})
            self.assertEqual([m["type"] for m in seen[1:]], ["track.start"])
            self.assertEqual(events[0]["pcm"], pcm)

            with self.assertRaises(WeChatError) as cm:
                await wx.call_media("c1", "ctl-1", "wrong")
            self.assertEqual(cm.exception.code, "not_owner")

            with self.assertRaises(WeChatError) as v2_cm:
                await wx.call_media("v2-call", "ctl-1", "own-1")
            self.assertEqual(v2_cm.exception.code, "unsupported_protocol_version")
        finally:
            await wx.close()
            await runner.cleanup()

    async def test_calls_socket_active_ping_keepalive_and_dead_peer_timeout(self):
        import base64
        import hashlib
        import struct
        from bridge.wechat import CallsSocket

        client_pings = 0
        answer_pings = True

        def ws_frame(opcode: int, payload: bytes) -> bytes:
            return bytes([0x80 | opcode, len(payload)]) + payload

        async def read_client_frame(reader: asyncio.StreamReader):
            try:
                hdr = await reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            mask = await reader.readexactly(4) if masked else b""
            data = await reader.readexactly(length) if length else b""
            if masked and data:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            return opcode, data

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            nonlocal client_pings
            try:
                req = await reader.readuntil(b"\r\n\r\n")
                lines = req.decode("latin-1").split("\r\n")
                hdrs = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, _, v in [ln.partition(":")]}
                accept = base64.b64encode(
                    hashlib.sha1((hdrs["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                writer.write((
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode())
                await writer.drain()
                op, _ = await read_client_frame(reader)
                self.assertEqual(op, 0x1)
                writer.write(ws_frame(0x1, json.dumps({"type": "hello", "protocolVersion": 3, "clientId": "kp"}).encode()))
                await writer.drain()

                while (frame := await read_client_frame(reader)) is not None:
                    fop, fdata = frame
                    if fop == 0x8:
                        break
                    if fop == 0x9:
                        client_pings += 1
                        if answer_pings:
                            writer.write(ws_frame(0xA, fdata))
                            if client_pings == 2:
                                writer.write(ws_frame(0x1, json.dumps({"type": "call.pending", "offer": None}).encode()))
                            await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # 1) Quiet server that answers Pings stays connected across multiple idle intervals and delivers events
            sock = await CallsSocket.connect(f"http://127.0.0.1:{port}/v1/accounts/acc1/calls/socket", "tok")
            sock.idle_ping_seconds = 0.04
            sock.pong_timeout_seconds = 0.08
            await sock.handshake()
            it = sock.events()
            ev = await asyncio.wait_for(anext(it), timeout=1.0)
            self.assertEqual(ev["type"], "call.pending")
            self.assertGreaterEqual(client_pings, 2)
            await sock.close()

            # 2) Half-open dead server that stops answering Pings raises TimeoutError cleanly
            answer_pings = False
            sock2 = await CallsSocket.connect(f"http://127.0.0.1:{port}/v1/accounts/acc1/calls/socket", "tok")
            sock2.idle_ping_seconds = 0.04
            sock2.pong_timeout_seconds = 0.04
            await sock2.handshake()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(anext(sock2.events()), timeout=1.0)
            await sock2.close()
        finally:
            server.close()
            await server.wait_closed()


class CallConcurrencyAndCrashHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import aiohttp
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(
                create_interval_seconds=0, sync_avatar=False,
                web_app_url="http://127.0.0.1/wxcall", web_app_listen="127.0.0.1:0",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.owner_id = 999
        await self.b.wx.resolve_account()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        await self.b.web_app.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-race", "conferenceInvitations": [],
            "capabilities": {"directAudio": True, "directVideo": True},
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
        })

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_withdraw_readiness_does_not_revoke_inflight_answer_or_reject(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")

        # Call A is pending (will be rejected) while Call B is simultaneously mid-answer awaiting call.offered
        await self.b.handle_call_event({"type": "call.pending", "offer": {
            "callId": "call-a", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        await self.b.handle_call_event({"type": "call.pending", "offer": {
            "callId": "call-b", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"}})

        b_ready_sent = asyncio.Event()
        release_b_offer = asyncio.Event()

        async def on_cmd(cmd):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                cid = (cmd.get("scope") or {}).get("callId")
                if cid == "call-a":
                    await self.b.handle_call_event({"type": "call.offered", "offer": {
                        "callId": "call-a", "revision": 2, "kind": "direct", "callType": "voice",
                        "callerId": "wxid_alice"}})
                elif cid == "call-b":
                    b_ready_sent.set()
                    async def deliver_b():
                        await release_b_offer.wait()
                        await self.b.handle_call_event({"type": "call.offered", "offer": {
                            "callId": "call-b", "revision": 2, "kind": "direct", "callType": "voice",
                            "callerId": "wxid_bob"}})
                    asyncio.create_task(deliver_b())
                return {"type": "command.result", "status": "accepted"}
            if cmd["type"] == "call.answer":
                return {"type": "command.result", "status": "accepted", "callId": "call-b", "ownerToken": "own-b"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        entry_a = self.b._active_calls["call-a"]
        entry_b = self.b._active_calls["call-b"]

        ans_task = asyncio.create_task(self.b.web_app.answer(entry_b, None))
        await asyncio.wait_for(b_ready_sent.wait(), timeout=2.0)

        # Reject Call A while Call B is still awaiting offered_event (before Call B enters sessions)
        await self.b._reject_call(entry_a)
        ready_false_mid = [c for c in self.sock.commands if c["type"] == "call.ready" and not c.get("ready")]
        self.assertEqual(ready_false_mid, [], "must not revoke call.ready while Call B is mid-answer")

        # Now let Call B finish answering and then end -> readiness is cleanly withdrawn at the end
        release_b_offer.set()
        await asyncio.wait_for(ans_task, timeout=2.0)
        self.assertTrue(self.b.web_app.has_session("call-b"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "call-b", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
        ready_false_end = [c for c in self.sock.commands if c["type"] == "call.ready" and not c.get("ready")]
        self.assertEqual(len(ready_false_end), 1)

    async def test_unexpected_media_crash_reports_and_hangs_up_call(self):
        self.daemon.add_thread("wxid_alice", "Alice")

        async def broken_call_media(call_id, client_id, owner_token, timeout=10.0):
            raise RuntimeError("unexpected codec explosion")

        self.b.wx.call_media = broken_call_media

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "crash-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "crash-1", "ownerToken": "own-cr"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "crash-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        entry = self.b._active_calls["crash-1"]
        await self.b.web_app.answer(entry, None)

        for _ in range(100):
            if any(c["type"] == "call.hangup" for c in self.sock.commands):
                break
            await asyncio.sleep(0.01)
        self.assertIn("call.hangup", [c["type"] for c in self.sock.commands])
        self.assertTrue(any("媒体中转异常中断" in m.text for m in self.b.bot.sent))

    async def test_media_capacity_error_names_reason_when_call_drops(self):
        from unittest import mock
        from bridge.webapp import calls as callweb
        from tests.fakes import _FakeMediaSocket
        self.daemon.add_thread("wxid_alice", "Alice")
        media = _FakeMediaSocket()

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            fmt = {"sampleRate": 16000, "channels": 1, "frameMs": 20}
            return media, {"type": "media.ready", "protocolVersion": 3,
                           "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                           "format": fmt}],
                           "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                                              "format": fmt}]}

        self.b.wx.call_media = call_media

        async def until(cond):
            for _ in range(200):
                if cond():
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("condition not met")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "cap-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "cap-1", "ownerToken": "own-cap"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "cap-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        entry = self.b._active_calls["cap-1"]
        with mock.patch.object(callweb, "MEDIA_CLOSE_GRACE_SECONDS", 0):
            await self.b.web_app.answer(entry, None)
            await until(lambda: bool(media.sent))  # track.start sent: media attached
            with self.assertLogs("bridge.webapp", level="WARNING") as logs:
                media.queue.put_nowait({"type": "call.error", "code": "capacity"})
                media.queue.put_nowait(None)  # daemon closes the socket
                await until(lambda: any(c["type"] == "call.hangup" for c in self.sock.commands))
        self.assertTrue(any("media error from agent-wechat: capacity" in line for line in logs.output))
        self.assertTrue(any("通话音频连接已断开：发往微信的音频积压" in m.text for m in self.b.bot.sent))

    async def test_same_origin_worklet_csp_and_page_audio_diag_logged_on_no_mic(self):
        from bridge.webapp import calls as callweb
        from tests.fakes import _FakeMediaSocket, _button_urls, _init_data

        async with self.http.get(self.base + "/worklet.js") as rw:
            self.assertEqual(rw.status, 200)
            self.assertIn("javascript", rw.headers.get("Content-Type", ""))
            wbody = await rw.text()
        self.assertIn("registerProcessor('bridge-io'", wbody)

        async with self.http.get(self.base + "/call/sometoken") as rp:
            self.assertEqual(rp.status, 200)
            csp = rp.headers.get("Content-Security-Policy", "")
        self.assertIn("worker-src 'self' blob:", csp)
        self.assertIn("media-src 'self' blob: mediastream:", csp)

        self.daemon.add_thread("wxid_alice", "Alice")
        media = _FakeMediaSocket()

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            return media, {
                "type": "media.ready",
                "protocolVersion": 3,
                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                                   "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
            }

        self.b.wx.call_media = call_media

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "ios-diag-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "ios-diag-1", "ownerToken": "own-d"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "ios-diag-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]

        ws = await self.http.ws_connect(self.base + "/ws")
        callweb.AUDIO_CHECK_SECONDS, saved_chk = 0.05, callweb.AUDIO_CHECK_SECONDS
        try:
            await ws.send_json({"type": "auth", "token": token, "initData": _init_data("123:abc", 999)})
            await asyncio.wait_for(ws.receive(), timeout=2.0)
            with self.assertLogs("bridge.webapp", level="INFO") as cm:
                await ws.send_json({"type": "answer"})
                await ws.send_json({
                    "type": "diag",
                    "engine": "worklet",
                    "ctxState": "interrupted",
                    "sampleRate": 48000,
                    "currentTime": 0.0,
                    "ticks": 0,
                    "trackState": "live",
                    "trackMuted": False,
                })
                media.queue.put_nowait({
                    "type": "audio.chunk", "trackId": 2, "generation": 1, "sequence": 1,
                    "timestampMicros": 0, "pcm": b"\x10\x00" * 320,
                })
                await asyncio.sleep(0.12)
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "ios-diag-1", "revision": 4, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
            joined_logs = "\n".join(cm.output)
            self.assertIn("no microphone audio from the call page", joined_logs)
            self.assertIn("ctxState=interrupted", joined_logs)
            self.assertIn("engine=worklet", joined_logs)
        finally:
            callweb.AUDIO_CHECK_SECONDS = saved_chk
            await ws.close()

    async def test_call_summary_reports_page_playback_underruns(self):
        import struct
        from tests.fakes import _FakeMediaSocket, _button_urls, _init_data

        self.daemon.add_thread("wxid_alice", "Alice")
        media = _FakeMediaSocket()

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            return media, {
                "type": "media.ready",
                "protocolVersion": 3,
                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                                   "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
            }

        self.b.wx.call_media = call_media

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "under-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "under-1", "ownerToken": "own-u"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "under-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]

        ws = await self.http.ws_connect(self.base + "/ws")
        try:
            await ws.send_json({"type": "auth", "token": token, "initData": _init_data("123:abc", 999)})
            await asyncio.wait_for(ws.receive(), timeout=2.0)
            with self.assertLogs("bridge.webapp", level="INFO") as cm:
                await ws.send_json({"type": "answer"})
                while True:
                    m = json.loads((await asyncio.wait_for(ws.receive(), timeout=2.0)).data)
                    if m.get("type") == "state" and m.get("phase") == "active":
                        break
                media.queue.put_nowait({
                    "type": "audio.chunk", "trackId": 2, "generation": 1, "sequence": 1,
                    "timestampMicros": 0, "pcm": b"\x10\x00" * 320,
                })
                for _ in range(3):
                    await ws.send_bytes(struct.pack("<h", 9000) * 320)
                # Periodic page report without an error: playback stats only.
                await ws.send_json({"type": "diag", "engine": "worklet", "ctxState": "running",
                                    "rxUnder": 7, "rxBufMs": 140})
                await asyncio.sleep(0.1)
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "under-1", "revision": 4, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
            joined_logs = "\n".join(cm.output)
            self.assertIn("(1 relayed to the page), page playback underruns 7 (jitter buffer 140 ms), "
                          "3 mic chunks from the page", joined_logs)
            self.assertNotIn("reported audio issue", joined_logs)
        finally:
            await ws.close()

    async def test_silent_mic_chunks_warn_with_diag_and_ending_retains_media_until_ended(self):
        import struct
        from bridge.webapp import calls as callweb
        from tests.fakes import _FakeMediaSocket, _button_urls, _init_data

        self.daemon.add_thread("wxid_alice", "Alice")
        media = _FakeMediaSocket()

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            return media, {
                "type": "media.ready",
                "protocolVersion": 3,
                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                                   "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
            }

        self.b.wx.call_media = call_media

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "silent-end-1", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "silent-end-1", "ownerToken": "own-s"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "silent-end-1", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]

        ws = await self.http.ws_connect(self.base + "/ws")
        callweb.AUDIO_CHECK_SECONDS, saved_chk = 0.06, callweb.AUDIO_CHECK_SECONDS
        try:
            await ws.send_json({"type": "auth", "token": token, "initData": _init_data("123:abc", 999)})
            await asyncio.wait_for(ws.receive(), timeout=2.0)
            with self.assertLogs("bridge.webapp", level="INFO") as cm:
                await ws.send_json({"type": "answer"})
                while True:
                    m = json.loads((await asyncio.wait_for(ws.receive(), timeout=2.0)).data)
                    if m.get("type") == "state" and m.get("phase") == "active":
                        break
                await ws.send_json({
                    "type": "diag",
                    "engine": "worklet",
                    "ctxState": "running",
                    "sampleRate": 48000,
                    "txFrames": 50,
                    "txNonZero": 0,
                    "inPeak": 0,
                    "txPeak": 0,
                    "aec": False,
                    "recovery": "raw_mic",
                    "trackState": "live",
                    "trackMuted": True,
                    "ageMs": 3412,
                    "gumMs": 640,
                })
                media.queue.put_nowait({
                    "type": "audio.chunk", "trackId": 2, "generation": 1, "sequence": 1,
                    "timestampMicros": 0, "pcm": b"\x10\x00" * 320,
                })
                # Send 5 all-zero PCM chunks from the page before AUDIO_CHECK_SECONDS fires
                for _ in range(5):
                    await ws.send_bytes(b"\x00\x00" * 320)
                await asyncio.sleep(0.10)

                # Now call enters "ending": page sees ended state, late mic chunks stop forwarding,
                # and /media stays open until "ended" so agent-wechat never drops /calls/socket!
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "silent-end-1", "revision": 4, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ending", "ownedByThisClient": True}})
                self.assertFalse(media.closed, "media socket must stay open during 'ending' until 'ended'")
                sent_before_ending = len(media.sent_bytes)
                await ws.send_bytes(struct.pack("<h", 12000) * 320)
                await asyncio.sleep(0.02)
                self.assertEqual(len(media.sent_bytes), sent_before_ending)

                # Terminal "ended" arrives -> media socket closes cleanly and logs nonzero/peak + diag
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "silent-end-1", "revision": 5, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
                self.assertTrue(media.closed)

            joined_logs = "\n".join(cm.output)
            self.assertIn("microphone chunks arrived", joined_logs)
            self.assertIn("audio is silent (nonzero: 0, peak: 0", joined_logs)
            self.assertIn("recovery=raw_mic", joined_logs)
            self.assertIn("trackMuted=True", joined_logs)
            self.assertIn("ageMs=3412, gumMs=640", joined_logs)
            self.assertIn("5 mic chunks from the page (nonzero 0, peak 0)", joined_logs)
        finally:
            callweb.AUDIO_CHECK_SECONDS = saved_chk
            await ws.close()




class TxBacklogTrimTests(unittest.TestCase):
    """The bridge mirrors agent-wechat's wall-clock-paced uplink queue and drops surplus mic audio."""

    def _session(self):
        from bridge.webapp import CallSession
        sess = SimpleNamespace(rate=16000, tx_trimmed_samples=0, _tx_backlog=0.0, _tx_backlog_at=0.0)
        return sess, lambda n, peak: CallSession._trim_tx_backlog(sess, n, peak)

    def test_real_time_stream_is_never_trimmed(self):
        from unittest import mock
        sess, trim = self._session()
        clock = [100.0]
        with mock.patch("bridge.webapp.calls.time.monotonic", lambda: clock[0]):
            for _ in range(500):  # 10 s of 20 ms chunks at exactly real time
                self.assertFalse(trim(320, 9000))
                clock[0] += 0.02
        self.assertEqual(sess.tx_trimmed_samples, 0)

    def test_burst_trims_quiet_chunks_first_then_any_above_hard_limit(self):
        from unittest import mock
        from bridge.webapp import TX_BACKLOG_HARD_MS, TX_BACKLOG_SOFT_MS
        sess, trim = self._session()
        with mock.patch("bridge.webapp.calls.time.monotonic", lambda: 50.0):
            loud_ok = sum(not trim(320, 9000) for _ in range(TX_BACKLOG_SOFT_MS // 20))
            self.assertEqual(loud_ok, TX_BACKLOG_SOFT_MS // 20)
            self.assertTrue(trim(320, 0))  # quiet chunk above the soft limit: dropped
            self.assertFalse(trim(320, 9000))  # loud chunk still fits under the hard limit
            kept = 1 + sum(not trim(320, 9000) for _ in range(50))
        self.assertLessEqual(sess._tx_backlog * 1000 / 16000, TX_BACKLOG_HARD_MS)
        self.assertEqual(loud_ok + kept, TX_BACKLOG_HARD_MS // 20)
        self.assertEqual(sess.tx_trimmed_samples, (1 + 51 - kept) * 320)

    def test_slow_drift_stays_bounded(self):
        from unittest import mock
        from bridge.webapp import TX_BACKLOG_HARD_MS
        sess, trim = self._session()
        clock = [0.0]
        with mock.patch("bridge.webapp.calls.time.monotonic", lambda: clock[0]):
            for i in range(15000):  # 5 min, page clock 0.5 % fast, every other chunk silent (iOS)
                trim(320, 0 if i % 2 else 9000)
                clock[0] += 0.02 / 1.005
        self.assertLessEqual(sess._tx_backlog * 1000 / 16000, TX_BACKLOG_HARD_MS)
        self.assertGreater(sess.tx_trimmed_samples, 0)

    def test_jitter_stalls_on_realtime_stream_do_not_drop_quiet_consonants_and_overrun_crossfades(self):
        import array
        from unittest import mock
        from bridge.webapp import CallSession
        from bridge.wechat import decode_wxcm_frame

        sess, trim = self._session()
        clock = [10.0]
        stall_starts = (12.00, 13.80, 15.60, 17.40, 19.20)
        with mock.patch("bridge.webapp.calls.time.monotonic", lambda: clock[0]):
            for idx in range(500):  # 10.0s @ exact 1.0x real-time (320 samples / 20ms)
                ideal_t = 10.0 + idx * 0.020
                arrive_t = ideal_t
                for st in stall_starts:
                    if st <= ideal_t < st + 0.150:
                        arrive_t = st + 0.150
                        break
                clock[0] = arrive_t
                peak = 220 if (idx % 4 == 3) else 9000
                trim(320, peak)
        self.assertEqual(
            sess.tx_trimmed_samples,
            0,
            f"WebApp CallSession falsely dropped {sess.tx_trimmed_samples} consonant samples after WebView jitter",
        )

        # Verify actual CallSession.from_page crossfades 8 leading samples across an overrun drop (+12000 -> -12000)
        sent_wxcm: list[bytes] = []

        class _RecMedia:
            async def send_bytes(self, b: bytes) -> None:
                sent_wxcm.append(b)

        fake_web = SimpleNamespace(bridge=SimpleNamespace(_calls_sock=None))
        cs = CallSession(fake_web, {"call_id": "c-xfade", "terminal": False}, "tok", False)  # type: ignore[arg-type]
        ws_marker = object()
        cs.active_ws = ws_marker  # type: ignore[assignment]
        cs.media = _RecMedia()
        cs.send_track = 1
        cs.send_gen = 1
        pos_pcm = array.array("h", [12000] * 320).tobytes()
        quiet_pcm = array.array("h", [150] * 320).tobytes()
        neg_pcm = array.array("h", [-12000] * 320).tobytes()

        async def _drive_overrun() -> None:
            with mock.patch("bridge.webapp.calls.time.monotonic", lambda: 50.0):
                for _ in range(6):  # 120ms reaches soft limit with +12000
                    await cs.from_page(ws_marker, pos_pcm)  # type: ignore[arg-type]
                await cs.from_page(ws_marker, quiet_pcm)  # type: ignore[arg-type]  # >120ms quiet -> dropped!
                await cs.from_page(ws_marker, neg_pcm)  # type: ignore[arg-type]  # loud -> kept, must crossfade!

        asyncio.run(_drive_overrun())
        self.assertEqual(cs.tx_trimmed_samples, 320)
        self.assertEqual(len(sent_wxcm), 7)
        resumed_payload = decode_wxcm_frame(sent_wxcm[-1])["payload"]  # type: ignore[index]
        resumed_samples = array.array("h")
        resumed_samples.frombytes(resumed_payload)
        self.assertGreater(
            resumed_samples[0],
            -10000,
            f"Overrun drop spliced +12000 -> {resumed_samples[0]} without crossfade",
        )
        prev_tail = 12000
        joined = [prev_tail, *list(resumed_samples[:12])]
        max_jump = max(abs(joined[i] - joined[i - 1]) for i in range(1, len(joined)))
        self.assertLess(max_jump, 5000, f"Post-trim splice caused {max_jump} click discontinuity")

        # Verify WebApp CallSession._video_to_page drops post-discontinuity H.264 P-frames & requests a fresh keyframe
        page_bytes: list[bytes] = []
        media_jsons: list[dict] = []

        class _PageWs:
            closed = False

            async def send_bytes(self, b: bytes) -> None:
                page_bytes.append(b)

        class _VidMedia:
            async def send_json(self, obj: dict) -> None:
                media_jsons.append(obj)

        fake_web_v = SimpleNamespace(
            bridge=SimpleNamespace(_calls_sock=None),
            is_ws_visible=lambda _ws: True,
        )
        csv = CallSession(
            fake_web_v,  # type: ignore[arg-type]
            {"call_id": "c-vdisc", "terminal": False},
            "tok",
            False,
            video_receive=True,
        )
        csv.active_ws = _PageWs()  # type: ignore[assignment]
        csv.media = _VidMedia()
        csv.video_rx_tracks[65538] = {"id": 65538, "codec": "h264", "active": True}

        async def _drive_vdisc() -> None:
            from bridge.wechat import WXCM_KIND_H264

            await csv._video_to_page({"trackId": 65538, "kind": WXCM_KIND_H264, "flags": 0x01, "payload": b"idr1"})
            await csv._video_to_page(
                {"trackId": 65538, "kind": WXCM_KIND_H264, "flags": 0x00, "payload": b"p-broken", "discontinuity": True}
            )
            await csv._video_to_page({"trackId": 65538, "kind": WXCM_KIND_H264, "flags": 0x01, "payload": b"idr2"})

        asyncio.run(_drive_vdisc())
        self.assertEqual(len(page_bytes), 2, "Broken post-discontinuity P-frame must not be forwarded to WebCodecs")
        self.assertEqual(media_jsons, [{"type": "video.request_keyframe", "trackId": 65538}])


class CallsLoopHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice")
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(mode="groups", create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        await self.b.wx.resolve_account()
        self.b.bot_me = SimpleNamespace(username="mybot", id=1)
        self.b.owner_id = 999

    async def asyncTearDown(self):
        await self.b.close()
        self.tmp.cleanup()

    async def test_calls_loop_backoff_does_not_reset_on_immediate_drop(self):
        from unittest import mock

        sleeps: list[float] = []
        connects = 0
        stop = asyncio.Event()

        class ImmediateDropSock(_FakeCallsSocket):
            def __init__(self, emit_event: bool = False):
                super().__init__()
                self._emit_event = emit_event

            async def events(self):
                if self._emit_event:
                    yield {"type": "call.error", "code": "noop"}
                return

        async def fake_calls_socket():
            nonlocal connects
            connects += 1
            # Connects 1 & 2 drop immediately after hello; connect 3 receives a post-hello event
            return ImmediateDropSock(emit_event=(connects == 3)), {"type": "hello", "clientId": f"c{connects}"}

        orig_sleep = asyncio.sleep

        async def capture_sleep(delay: float):
            sleeps.append(delay)
            if len(sleeps) >= 3:
                stop.set()
            await orig_sleep(0)

        self.b.wx.calls_socket = fake_calls_socket
        with mock.patch("bridge.calls.asyncio.sleep", side_effect=capture_sleep), \
             mock.patch("bridge.calls.random.uniform", return_value=0.1):
            task = asyncio.create_task(self.b.calls_loop())
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        # Drop 1: 1.0 + 0.1; Drop 2 (immediate, no post-hello): 2.0 + 0.1 (NOT reset!); Drop 3 (post-hello): reset to 1.0 + 0.1
        self.assertAlmostEqual(sleeps[0], 1.1, places=3)
        self.assertAlmostEqual(sleeps[1], 2.1, places=3)
        self.assertAlmostEqual(sleeps[2], 1.1, places=3)

    async def test_calls_loop_does_not_block_on_slow_ensure_chat(self):
        from unittest import mock

        class PushableCallsSock(_FakeCallsSocket):
            def __init__(self):
                super().__init__()
                self._q: asyncio.Queue[dict | None] = asyncio.Queue()

            def push(self, ev: dict) -> None:
                self._q.put_nowait(ev)

            async def events(self):
                while True:
                    ev = await self._q.get()
                    if ev is None:
                        return
                    yield ev

        sock = PushableCallsSock()
        ensure_entered = asyncio.Event()
        ensure_release = asyncio.Event()
        track_seen = asyncio.Event()
        tracks_received: list[dict] = []

        async def slow_ensure_chat(thread: dict):
            ensure_entered.set()
            await ensure_release.wait()
            self.b.store.link(thread["id"], -700, thread.get("displayName") or thread["id"])
            return -700

        async def on_track(ev: dict):
            tracks_received.append(ev)
            track_seen.set()

        self.b.ensure_chat = slow_ensure_chat
        self.b.web_app = SimpleNamespace(
            on_track_event=on_track,
            on_entry_changed=mock.AsyncMock(),
            can_answer=lambda _e: False,
            has_session=lambda _cid: False,
            stop=mock.AsyncMock(),
        )

        async def fake_calls_socket():
            return sock, {"type": "hello", "clientId": "c-slow"}

        self.b.wx.calls_socket = fake_calls_socket
        loop_task = asyncio.create_task(self.b.calls_loop())
        try:
            await asyncio.sleep(0.02)
            # 1) Incoming offer triggers slow ensure_chat
            sock.push({
                "type": "call.offered",
                "offer": {"callId": "slow-c1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
            })
            await asyncio.wait_for(ensure_entered.wait(), timeout=1.0)

            # 2) While ensure_chat is blocked, track.* and call.state(ended) MUST still be processed immediately!
            sock.push({"type": "track.added", "callId": "other-call", "track": {"trackId": 9}})
            await asyncio.wait_for(track_seen.wait(), timeout=1.0)
            self.assertEqual(len(tracks_received), 1)

            sock.push({
                "type": "call.state",
                "call": {
                    "callId": "slow-c1", "revision": 2, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended",
                },
            })
            for _ in range(50):
                if self.b._active_calls.get("slow-c1", {}).get("terminal"):
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.b._active_calls["slow-c1"]["terminal"])

            # 3) Release ensure_chat -> card is sent with final ended status (no stale ringing button)
            ensure_release.set()
            for _ in range(50):
                if self.b.bot.sent:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(self.b.bot.sent), 1)
            self.assertIn("已结束", self.b.bot.sent[0].text)
            self.assertIsNone(self.b.bot.sent[0].kwargs.get("buttons"))
        finally:
            loop_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await loop_task

    async def test_dial_requests_eviction_cancels_expire_task_and_marks_not_live(self):
        from unittest import mock

        self.b.web_app = SimpleNamespace(
            can_dial=lambda _conf, video=False: False,
            link=lambda tok: f"https://example.com/{tok}",
            token_for_dial=lambda req, video=False: req["dial_id"],
            stop=mock.AsyncMock(),
        )
        old_tasks: list[asyncio.Task] = []
        old_reqs: list[dict] = []
        for i in range(51):
            t = asyncio.create_task(asyncio.sleep(60))
            req = {
                "dial_id": f"old-{i}",
                "kind": "direct",
                "call_type": "voice",
                "contact_id": "wxid_alice",
                "thread_id": "wxid_alice",
                "name": "Alice",
                "chat_id": -500,
                "msg_id": i + 1,
                "status_text": "ready",
                "live": True,
                "dialing": False,
                "call_id": None,
                "expire_task": t,
            }
            self.b._dial_requests[req["dial_id"]] = req
            old_reqs.append(req)
            old_tasks.append(t)

        new_req = {
            "dial_id": "new-52",
            "kind": "direct",
            "call_type": "voice",
            "contact_id": "wxid_alice",
            "thread_id": "wxid_alice",
            "name": "Alice",
            "chat_id": -500,
            "msg_id": None,
            "status_text": "ready",
            "live": True,
            "dialing": False,
            "call_id": None,
            "expire_task": None,
        }
        await self.b._post_dial_request(new_req, None)
        await asyncio.sleep(0)
        self.assertNotIn("old-0", self.b._dial_requests)
        self.assertFalse(old_reqs[0]["live"])
        self.assertTrue(old_tasks[0].cancelled())
        self.assertIsNone(old_reqs[0]["expire_task"])
        for t in old_tasks[1:]:
            t.cancel()
        await asyncio.gather(*old_tasks, return_exceptions=True)


class CallDialToneTests(unittest.TestCase):
    def test_v45_call_html_soft_ripple_dial_tone_synthesis_and_policy(self):
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        html = load_text("call.html")
        for needle in (
            "DIAL_TONE_LOOP_SEC",
            "renderSoftRippleDialSamples",
            "getDialToneBuffer",
            "inspectConferenceDialState",
            "shouldPlayRingback",
            "pagehide",
            "beforeunload",
        ):
            self.assertIn(needle, html)

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreaterEqual(len(scripts), 2)
        main_js = scripts[-1].replace("__CFG__", '{"base":""}').replace("__WORKLET__", '""')

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        # 1) Syntax check full call.html script via stdin (avoids Windows argv length limits)
        res = subprocess.run(
            [node, "-e", "new Function(require('fs').readFileSync(0, 'utf8'));"],
            input=main_js,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        # 2) Verify Soft Ripple waveform bounds & conference roster policy
        m_synth = re.search(
            r"(const DIAL_TONE_LOOP_SEC = .*?function inspectConferenceDialState\(participants\) \{.*?\n  \})",
            main_js,
            re.S,
        )
        self.assertIsNotNone(m_synth)
        harness = m_synth.group(1) + r"""
const samples = renderSoftRippleDialSamples(48000);
if (samples.length !== 192000) throw new Error("bad length " + samples.length);
let peak = 0;
for (let i = 0; i < samples.length; i++) {
  if (!Number.isFinite(samples[i])) throw new Error("non-finite sample");
  const a = Math.abs(samples[i]);
  if (a > peak) peak = a;
}
if (!(peak > 0.03 && peak <= 0.255)) throw new Error("unexpected peak " + peak);
const r1 = inspectConferenceDialState([
  {self: true, joined: true, status: "joined"},
  {self: false, joined: false, membership: "invited", status: "acknowledged"},
]);
if (r1.hasRemoteJoined || r1.allRemotesTerminal) throw new Error("r1 wrong");
const r2 = inspectConferenceDialState([
  {self: true, joined: true, status: "joined"},
  {self: false, joined: true, membership: "joined", status: "joined"},
]);
if (!r2.hasRemoteJoined || r2.allRemotesTerminal) throw new Error("r2 wrong");
const r3 = inspectConferenceDialState([
  {self: true, joined: true, status: "joined"},
  {self: false, joined: false, membership: "left", status: "rejected"},
  {self: false, joined: false, membership: "invited", status: "no_response"},
]);
if (r3.hasRemoteJoined || !r3.allRemotesTerminal) throw new Error("r3 wrong");
"""
        res2 = subprocess.run([node, "-e", harness], capture_output=True, text=True)
        self.assertEqual(res2.returncode, 0, res2.stderr)
