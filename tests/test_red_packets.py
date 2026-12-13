"""WeChat Pay ordinary red packet inspection and opening (agent-wechat >= 4.7.0)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.red_packets import (
    format_cents,
    format_claim_time,
    is_pre_send_open_error,
)
from bridge.store import Store
from bridge.wechat import (
    WeChatClient,
    WeChatError,
    is_ordinary_red_packet,
    is_red_packet_message,
)
from tests.fakes import ACC, AVATAR, FakeBot, FakeDaemon, FakeUser, _CallbackEvent

BOB = "wxid_bob"
ALICE = "wxid_alice"
ROOM = "room@chatroom"


class RedPacketStoreAndClientTests(unittest.IsolatedAsyncioTestCase):
    def test_store_red_packet_id_idempotent_server_backfill_and_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / "bridge.db", max_red_packets=2, prune_interval=100)
            try:
                long_mid = "bXNnXzA6TXNnXzAxMjM0NTY3ODlhYmNkZWYwMTIzNDU2Nzg5YWJjZGVmOjEyMzQ1Njc4OTA"
                self.assertGreater(len(long_mid), 64)

                rpid1 = st.red_packet_id(long_mid, "wxid_bob", "9001")
                self.assertEqual(len(rpid1), 16)
                self.assertTrue(rpid1.isalnum())
                # Same wx_msg returns the exact same short ID.
                self.assertEqual(st.red_packet_id(long_mid, "wxid_bob", "9001"), rpid1)
                # Same (wx_thread, wx_server) with updated wx_msg reuses the same ID and updates wx_msg.
                rpid_srv = st.red_packet_id("mid_updated_after_resync", "wxid_bob", "9001")
                self.assertEqual(rpid_srv, rpid1)
                rec = st.get_red_packet(rpid1)
                self.assertIsNotNone(rec)
                self.assertEqual(rec["wx_msg"], "mid_updated_after_resync")
                self.assertEqual(rec["wx_thread"], "wxid_bob")
                self.assertEqual(rec["wx_server"], "9001")

                # Adding two more and pruning to max_red_packets=2 drops the oldest entry.
                rpid2 = st.red_packet_id("mid_2", "wxid_bob", "9002")
                rpid3 = st.red_packet_id("mid_3", "wxid_bob", "9003")
                removed = st.prune()
                self.assertEqual(removed["red_packets"], 1)
                self.assertIsNone(st.get_red_packet(rpid1))
                self.assertIsNotNone(st.get_red_packet(rpid2))
                self.assertIsNotNone(st.get_red_packet(rpid3))
            finally:
                st.close()

    def test_red_packet_message_predicates(self):
        ordinary = {"type": 49, "appMessageType": 2001, "summary": {"kind": "red_packet", "scene": "ordinary", "status": "unopened"}}
        enterprise = {"type": 49, "appMessageType": 2001, "summary": {"kind": "red_packet", "scene": "enterprise", "status": "unknown"}}
        split_bill = {"type": 49, "appMessageType": 2001, "summary": {"kind": "split_bill", "title": "AA"}}
        transfer = {"type": 49, "appMessageType": 2000, "summary": {"kind": "transfer", "status": "pending"}}

        self.assertTrue(is_red_packet_message(ordinary))
        self.assertTrue(is_ordinary_red_packet(ordinary))
        self.assertTrue(is_red_packet_message(enterprise))
        self.assertFalse(is_ordinary_red_packet(enterprise))
        self.assertFalse(is_red_packet_message(split_bill))
        self.assertFalse(is_ordinary_red_packet(split_bill))
        self.assertFalse(is_red_packet_message(transfer))
        self.assertFalse(is_red_packet_message(None))

    async def test_client_red_packet_inspect_and_pagination_queries(self):
        daemon = FakeDaemon()
        daemon.red_packet_views["rp_1"] = {
            "messageId": "rp_1",
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "Bob",
            "senderUsername": "wxid_bob",
            "wishing": "恭喜发财",
            "detail": None,
        }
        daemon.red_packet_details[("rp_1", 11, "ts_1")] = {
            "messageId": "rp_1",
            "kind": "lucky_draw",
            "redPacketStatus": "opened",
            "canOpen": False,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "Bob",
            "senderUsername": "wxid_bob",
            "wishing": "恭喜发财",
            "detail": {
                "amountCents": 888,
                "receivedCount": 2,
                "receivedAmountCents": 1888,
                "totalCount": 5,
                "totalAmountCents": 2000,
                "records": [{"recipientName": "Alice", "recipientUsername": "wxid_alice", "amountCents": 1000}],
                "nextOffset": None,
                "beforeTimestamp": None,
            },
        }
        wx = WeChatClient("http://fake", "secret-token", ACC, read_retry_delays=(0.0, 0.0))
        wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            view = await wx.red_packet("rp_1")
            self.assertEqual(view["messageId"], "rp_1")
            self.assertTrue(view["canOpen"])
            self.assertEqual(daemon.red_packet_inspects[-1], ("rp_1", {}))

            page = await wx.red_packet("rp_1", detail=True, offset=11, before_timestamp="ts_1", limit=20)
            self.assertEqual(page["detail"]["amountCents"], 888)
            self.assertEqual(
                daemon.red_packet_inspects[-1],
                ("rp_1", {"detail": "true", "offset": "11", "beforeTimestamp": "ts_1", "limit": "20"}),
            )

            # Invalid pagination (offset without beforeTimestamp) returns 400.
            with self.assertRaises(WeChatError) as ctx:
                await wx.red_packet("rp_1", detail=True, offset=11)
            self.assertEqual(ctx.exception.status, 400)
        finally:
            await wx.close()

    async def test_client_open_red_packet_never_retries_on_5xx_or_timeout(self):
        attempts = 0

        def fail_500(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(500, json={"error": {"code": "internal_error", "retryable": True}})

        wx = WeChatClient("http://fake", "secret-token", ACC, read_retry_delays=(0.0, 0.0))
        wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(fail_500),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            with self.assertRaises(WeChatError) as ctx:
                await wx.open_red_packet("rp_once")
            self.assertEqual(ctx.exception.status, 500)
            self.assertEqual(attempts, 1)
        finally:
            await wx.close()

        timeout_attempts = 0

        def fail_timeout(request: httpx.Request) -> httpx.Response:
            nonlocal timeout_attempts
            timeout_attempts += 1
            raise httpx.ReadTimeout("timed out")

        wx2 = WeChatClient("http://fake", "secret-token", ACC, read_retry_delays=(0.0, 0.0))
        wx2.http = httpx.AsyncClient(
            transport=httpx.MockTransport(fail_timeout),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            with self.assertRaises(httpx.ReadTimeout):
                await wx2.open_red_packet("rp_timeout")
            self.assertEqual(timeout_attempts, 1)
        finally:
            await wx2.close()


class RedPacketBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(BOB, "小王", relation="friend")
        self.daemon.add_thread(ALICE, "老李", kind="direct")
        self.daemon.add_contact(ALICE, "老李", relation="friend")
        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.daemon.group_members[ROOM] = [
            {"id": "wxid_me", "displayName": "我"},
            {"id": BOB, "displayName": "小王"},
            {"id": ALICE, "displayName": "老李"},
        ]

        self.daemon.add_message("init_bob", BOB, "你好", sender=BOB)
        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": "init_bob", "threadId": BOB, "origin": "live"}})
        self.bob_chat = self.b.store.chat_for_thread(BOB)

        self.daemon.add_message("init_room", ROOM, "大家好", sender=BOB)
        await self.b.handle_event({"cursor": "2", "kind": "message.committed",
                                   "data": {"messageId": "init_room", "threadId": ROOM, "origin": "live"}})
        self.room_chat = self.b.store.chat_for_thread(ROOM)

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    def _add_rp(
        self,
        mid: str,
        thread_id: str,
        *,
        scene: str = "ordinary",
        status: str = "unopened",
        direction: str = "incoming",
        sender: str | None = None,
        greeting: str = "恭喜发财，大吉大利",
        recipient_id: str | None = None,
        server: str = "7001",
    ) -> dict:
        summary: dict = {"kind": "red_packet", "scene": scene, "status": status, "greeting": greeting}
        if recipient_id:
            summary["recipientId"] = recipient_id
        self.daemon.add_message(
            mid,
            thread_id,
            body="",
            type_=49,
            appMessageType=2001,
            direction=direction,
            sender=sender or ("wxid_me" if direction == "outgoing" else BOB),
            server=server,
            summary=summary,
        )
        return self.daemon.messages[mid]

    @staticmethod
    def _flat_buttons(buttons) -> list:
        return [btn for row in (buttons or []) for btn in row]

    @staticmethod
    def _btn_data(btn) -> bytes:
        if hasattr(btn, "type") and hasattr(btn.type, "data"):
            return btn.type.data
        if hasattr(btn, "button") and hasattr(btn.button, "data"):
            return btn.button.data
        return btn.data

    @staticmethod
    def _btn_url(btn) -> str | None:
        if hasattr(btn, "type") and hasattr(btn.type, "url"):
            return btn.type.url
        if hasattr(btn, "button") and hasattr(btn.button, "url"):
            return btn.button.url
        return getattr(btn, "url", None)

    def test_helpers_cents_claim_time_and_pre_send_classification(self):
        self.assertEqual(format_cents(0), "¥0.00")
        self.assertEqual(format_cents(888), "¥8.88")
        self.assertEqual(format_cents(5), "¥0.05")
        self.assertEqual(format_cents(-120), "-¥1.20")

        # Epoch seconds same day vs different day in UTC+8, plus preformatted text pass-through.
        now = 1765584000.0  # 2025-12-13 08:00:00 +08:00
        self.assertEqual(format_claim_time(str(int(now) + 3900), now=now), "09:05")
        self.assertEqual(format_claim_time(str(int(now) - 86400), now=now), "12-12 08:00")
        self.assertEqual(format_claim_time("昨天 21:30", now=now), "昨天 21:30")
        self.assertEqual(format_claim_time(""), "")

        # Pre-send vs post-send error classification.
        self.assertTrue(is_pre_send_open_error(WeChatError(403, "forbidden")))
        self.assertTrue(is_pre_send_open_error(WeChatError(404, "not_found")))
        self.assertTrue(is_pre_send_open_error(WeChatError(409, "red_packet_target_unavailable")))
        self.assertTrue(is_pre_send_open_error(WeChatError(502, "red_packet_status_unavailable")))
        self.assertTrue(is_pre_send_open_error(WeChatError(503, "service_stopping")))
        self.assertTrue(is_pre_send_open_error(WeChatError(503, "media_disconnected")))
        self.assertFalse(is_pre_send_open_error(WeChatError(500, "internal_error")))
        self.assertFalse(is_pre_send_open_error(WeChatError(502, "bad_gateway")))
        self.assertFalse(is_pre_send_open_error(WeChatError(504, "gateway_timeout")))
        self.assertFalse(is_pre_send_open_error(httpx.ReadTimeout("timeout")))

    async def test_button_matrix_with_and_without_webapp(self):
        # 1) Enterprise red packet -> no buttons
        m_ent = self._add_rp("rp_ent", ROOM, scene="enterprise", status="unknown", server="7101")
        self.assertIsNone(await self.b._red_packet_buttons(m_ent))

        # 2) Direct incoming unopened (pure Bot) -> [拆红包, 查看详情] inline in one row
        m_in = self._add_rp("rp_in", BOB, status="unopened", server="7102")
        btns = await self.b._red_packet_buttons(m_in)
        self.assertEqual(len(btns), 1)
        self.assertEqual([b.text for b in btns[0]], ["🧧 拆红包", "📋 查看详情"])
        self.assertTrue(self._btn_data(btns[0][0]).startswith(b"rpo:"))
        self.assertTrue(self._btn_data(btns[0][1]).startswith(b"rpv:"))
        self.assertLessEqual(len(self._btn_data(btns[0][0])), 64)

        # 3) Direct incoming with status == "unknown" -> still openable
        m_unk = self._add_rp("rp_unk", BOB, status="unknown", server="7103")
        btns_unk = await self.b._red_packet_buttons(m_unk)
        self.assertEqual([b.text for b in btns_unk[0]], ["🧧 拆红包", "📋 查看详情"])

        # 4) Direct outgoing -> view-only
        m_out_direct = self._add_rp("rp_out_d", BOB, status="unopened", direction="outgoing", server="7104")
        btns_od = await self.b._red_packet_buttons(m_out_direct)
        self.assertEqual([b.text for b in btns_od[0]], ["🧧 查看红包详情"])

        # 5) Group outgoing (lucky draw sent by self) -> openable!
        m_out_grp = self._add_rp("rp_out_g", ROOM, status="unopened", direction="outgoing", server="7105")
        btns_og = await self.b._red_packet_buttons(m_out_grp)
        self.assertEqual([b.text for b in btns_og[0]], ["🧧 拆红包", "📋 查看详情"])

        # 6) Exclusive red packet for someone else vs for self
        m_excl_other = self._add_rp("rp_ex_o", ROOM, status="unopened", recipient_id=ALICE, server="7106")
        self.assertEqual([b.text for b in (await self.b._red_packet_buttons(m_excl_other))[0]], ["🧧 查看红包详情"])
        m_excl_me = self._add_rp("rp_ex_m", ROOM, status="unopened", recipient_id="wxid_me", server="7107")
        self.assertEqual([b.text for b in (await self.b._red_packet_buttons(m_excl_me))[0]], ["🧧 拆红包", "📋 查看详情"])

        # 7) Settled (opened / all_opened / expired) -> view-only
        for st in ("opened", "all_opened", "expired"):
            m_st = self._add_rp(f"rp_{st}", ROOM, status=st, server=f"71{st}")
            self.assertEqual([b.text for b in (await self.b._red_packet_buttons(m_st))[0]], ["🧧 查看红包详情"])

        # 8) With web_app enabled -> [拆红包] stays inline callback, [查看详情] / [查看红包详情] become URL buttons
        async def _noop():
            return None
        self.b.web_app = SimpleNamespace(
            red_packet_link=lambda rpid: f"https://t.me/mybot/app?startapp=p_{rpid}",
            stop=_noop,
        )
        btns_web = await self.b._red_packet_buttons(m_in)
        self.assertEqual([b.text for b in btns_web[0]], ["🧧 拆红包", "📋 查看详情"])
        self.assertTrue(self._btn_data(btns_web[0][0]).startswith(b"rpo:"))
        self.assertIsNotNone(self._btn_url(btns_web[0][1]))
        self.assertIn("?startapp=p_", self._btn_url(btns_web[0][1]))

        # 9) Uncertain state -> [刷新状态] + [查看详情] (hides 拆红包)
        self.b._red_packet_uncertain.add("rp_in")
        btns_unc = await self.b._red_packet_buttons(m_in)
        self.assertEqual([b.text for b in btns_unc[0]], ["🔄 刷新状态", "📋 查看详情"])
        self.assertTrue(self._btn_data(btns_unc[0][0]).startswith(b"rpr:"))
        self.assertIn("?startapp=p_", self._btn_url(btns_unc[0][1]))

    async def test_one_click_open_done_syncs_message_and_replies_with_receipt(self):
        long_mid = "bXNnXzA6TXNnXzAxMjM0NTY3ODlhYmNkZWYwMTIzNDU2Nzg5YWJjZGVmOjAwMDAx"
        self._add_rp(long_mid, ROOM, status="unopened", greeting="发个红包", server="7201")
        async def _noop():
            return None
        self.b.web_app = SimpleNamespace(
            red_packet_link=lambda rpid: f"https://t.me/mybot/app?startapp=p_{rpid}",
            stop=_noop,
        )
        await self.b.handle_event({"cursor": "10", "kind": "message.committed",
                                   "data": {"messageId": long_mid, "threadId": ROOM, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        self.assertEqual([b.text for b in self._flat_buttons(bridged.kwargs["buttons"])], ["🧧 拆红包", "📋 查看详情"])
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])
        self.assertLessEqual(len(open_cb), 64)
        # Never calls GET /red-packet automatically on arrival.
        self.assertEqual(self.daemon.red_packet_inspects, [])

        self.daemon.red_packet_open_results[long_mid] = {
            "messageId": long_mid,
            "outcome": "done",
            "sent": True,
            "kind": "lucky_draw",
            "redPacketStatus": "opened",
            "senderName": "小王",
            "wishing": "发个红包",
            "systemMessage": "你领取了小王的红包",
            "detail": {
                "amountCents": 888,
                "receivedCount": 2,
                "receivedAmountCents": 1888,
                "totalCount": 5,
                "totalAmountCents": 2000,
                "changeWording": "已存入零钱，可直接消费",
                "records": [
                    {"recipientName": "老李", "amountCents": 1000, "gameTips": "手气最佳"},
                    {"recipientName": "我", "amountCents": 888},
                ],
                "nextOffset": None,
                "beforeTimestamp": None,
            },
        }
        ev = _CallbackEvent(999, open_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev)

        self.assertEqual(self.daemon.red_packet_opens, [long_mid])
        self.assertIn("¥8.88", ev.answers[-1][0])
        # Original bridged message updated in place: status becomes 已领取 and buttons become view-only Mini App URL.
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id and e[2] is not None)
        self.assertIn("已领取", last_edit[2])
        self.assertEqual([b.text for b in self._flat_buttons(last_edit[3]["buttons"])], ["🧧 查看红包详情"])
        # Reply card shows claimed amount, change wording, progress, and Mini App full-detail button.
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), bridged.id)
        self.assertIn("¥8.88", reply.text)
        self.assertIn("已存入零钱", reply.text)
        self.assertIn("2/5", reply.text)
        self.assertEqual([b.text for b in self._flat_buttons(reply.kwargs["buttons"])], ["📋 查看完整领取记录"])

    async def test_open_refused_pre_send_error_and_post_send_unknown_then_refresh(self):
        mid = "rp_err_flow"
        self._add_rp(mid, BOB, status="unopened", server="7301")
        await self.b.handle_event({"cursor": "20", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": BOB, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])

        # 1) Refused (real_name_required) -> restores [拆红包, 查看详情] and sends guidance
        self.daemon.red_packet_open_results[mid] = {
            "messageId": mid,
            "outcome": "refused",
            "sent": True,
            "refusal": "real_name_required",
            "errorMessage": "需先实名认证",
        }
        ev1 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev1)
        self.assertIn("实名认证", self.b.bot.sent[-1].text)
        self.assertEqual([b.text for b in self._flat_buttons(self.b.bot.edited[-1][3]["buttons"])], ["🧧 拆红包", "📋 查看详情"])

        # 2) Pre-send 502 red_packet_status_unavailable -> restores [拆红包, 查看详情] (NOT uncertain)
        self.daemon.red_packet_open_errors[mid] = (502, "red_packet_status_unavailable")
        ev2 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev2)
        self.assertNotIn(mid, self.b._red_packet_uncertain)
        self.assertEqual([b.text for b in self._flat_buttons(self.b.bot.edited[-1][3]["buttons"])], ["🧧 拆红包", "📋 查看详情"])

        # 3) Post-send ReadTimeout -> switches to uncertain ([刷新状态, 查看详情]), NEVER retries
        opens_before = len(self.daemon.red_packet_opens)
        self.daemon.red_packet_open_errors[mid] = httpx.ReadTimeout("lost reply")
        ev3 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev3)
        self.assertEqual(len(self.daemon.red_packet_opens), opens_before + 1)
        self.assertIn(mid, self.b._red_packet_uncertain)
        unc_btns = self._flat_buttons(self.b.bot.edited[-1][3]["buttons"])
        self.assertEqual([b.text for b in unc_btns], ["🔄 刷新状态", "📋 查看详情"])
        self.assertIn("未收到微信回执", self.b.bot.sent[-1].text)

        # 4) Clicking [刷新状态] (`rpr:`) when WeChat confirms still openable -> restores [拆红包, 查看详情]
        refresh_cb = self._btn_data(unc_btns[0])
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "direct",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": False,
            "isSender": False,
            "senderName": "小王",
            "wishing": "恭喜发财，大吉大利",
            "detail": None,
        }
        ev4 = _CallbackEvent(999, refresh_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev4)
        self.assertNotIn(mid, self.b._red_packet_uncertain)
        self.assertEqual([b.text for b in self._flat_buttons(self.b.bot.edited[-1][3]["buttons"])], ["🧧 拆红包", "📋 查看详情"])

        # 5) Ambiguous 500 internal_error -> ALSO enters uncertain state
        self.daemon.red_packet_open_errors[mid] = (500, "internal_error")
        ev5 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev5)
        self.assertIn(mid, self.b._red_packet_uncertain)
        self.assertEqual([b.text for b in self._flat_buttons(self.b.bot.edited[-1][3]["buttons"])], ["🔄 刷新状态", "📋 查看详情"])

    async def test_pure_bot_view_cover_detail_pagination_and_message_updated_sync(self):
        mid = "rp_grp_pages"
        self._add_rp(mid, ROOM, status="unopened", server="7401")
        await self.b.handle_event({"cursor": "30", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        view_cb = self._btn_data(bridged.kwargs["buttons"][0][1])

        # Cover with canOpen=True, canViewDetails=True, detail=None
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "wishing": "大家快来抢",
            "detail": None,
        }
        self.daemon.red_packet_details[(mid, 0, "")] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "wishing": "大家快来抢",
            "detail": {
                "amountCents": 0,
                "receivedCount": 1,
                "receivedAmountCents": 500,
                "totalCount": 3,
                "totalAmountCents": 0,
                "records": [{"recipientName": "老李", "amountCents": 500, "receivedAtText": "10:01"}],
                "nextOffset": 1,
                "beforeTimestamp": "cursor_p2",
            },
        }
        self.daemon.red_packet_details[(mid, 1, "cursor_p2")] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "all_opened",
            "canOpen": False,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "wishing": "大家快来抢",
            "detail": {
                "amountCents": 0,
                "receivedCount": 3,
                "receivedAmountCents": 1500,
                "totalCount": 3,
                "totalAmountCents": 1500,
                "records": [{"recipientName": "张三", "amountCents": 700, "gameTips": "手气最佳"}],
                "nextOffset": None,
                "beforeTimestamp": None,
            },
        }

        ev_cover = _CallbackEvent(999, view_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_cover)
        cover_msg = self.b.bot.sent[-1]
        self.assertIn("大家快来抢", cover_msg.text)
        cover_btns = self._flat_buttons(cover_msg.kwargs["buttons"])
        self.assertIn("📜 查看领取记录", [b.text for b in cover_btns])
        detail_tok = next(self._btn_data(b) for b in cover_btns if b.text == "📜 查看领取记录")

        # Click 查看领取记录 -> page 1 with next button
        ev_det = _CallbackEvent(999, detail_tok, chat_id=self.room_chat, msg_id=cover_msg.id)
        await self.b.on_bot_callback(ev_det)
        det_text, det_kw = ev_det.edits[-1]
        self.assertIn("老李", det_text)
        self.assertIn("¥5.00", det_text)
        next_tok = next(self._btn_data(b) for b in self._flat_buttons(det_kw["buttons"]) if "下一页" in b.text)

        # Click 下一页 -> page 2 with item #2 and 手气最佳
        ev_more = _CallbackEvent(999, next_tok, chat_id=self.room_chat, msg_id=cover_msg.id)
        await self.b.on_bot_callback(ev_more)
        more_text, _ = ev_more.edits[-1]
        self.assertIn("2. 张三", more_text)
        self.assertIn("手气最佳", more_text)

        # message.updated (payment_status_changed from phone) updates original bridged message text & buttons
        self.daemon.messages[mid]["summary"]["status"] = "expired"
        await self.b.handle_event({"cursor": "31", "kind": "message.updated",
                                   "data": {"messageId": mid, "threadId": ROOM, "change": "payment_status_changed"}})
        upd_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertIn("已过期", upd_edit[2])
        self.assertEqual([b.text for b in self._flat_buttons(upd_edit[3]["buttons"])], ["🧧 查看红包详情"])

    async def test_open_guardrails_auth_busy_403_404_settled_and_pruned_rpid_fallback(self):
        mid = "rp_guard"
        self._add_rp(mid, BOB, status="unopened", server="7501")
        await self.b.handle_event({"cursor": "40", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": BOB, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])

        # Non-owner blocked
        ev_other = _CallbackEvent(12345, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_other)
        self.assertTrue(ev_other.answers[-1][1])
        self.assertEqual(self.daemon.red_packet_opens, [])

        # Busy guard prevents duplicate in-flight open
        self.b._red_packet_busy.add(mid)
        try:
            ev_busy = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
            await self.b.on_bot_callback(ev_busy)
            self.assertIn("拆开中", ev_busy.answers[-1][0])
            self.assertEqual(self.daemon.red_packet_opens, [])
        finally:
            self.b._red_packet_busy.discard(mid)

        # 403 insufficient_scope & 404 old daemon
        self.daemon.red_packet_open_errors[mid] = (403, "insufficient_scope")
        ev_403 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_403)
        self.assertIn("admin", self.b.bot.sent[-1].text)

        self.daemon.red_packet_open_errors[mid] = (404, "not_found")
        ev_404 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_404)
        self.assertIn("4.7.0", self.b.bot.sent[-1].text)

        # Pruned red_packets table row still resolves via msgmap fallback and handles settled outcome
        self.daemon.red_packet_open_errors.pop(mid)
        self.b.store.db.execute("DELETE FROM red_packets")
        self.daemon.red_packet_open_results[mid] = {
            "messageId": mid,
            "outcome": "settled",
            "sent": False,
            "redPacketStatus": "all_opened",
            "statusMessage": "手慢了，红包派完了",
        }
        ev_settled = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_settled)
        self.assertIn("派完了", self.b.bot.sent[-1].text)
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertIn("已领完", last_edit[2])
        self.assertEqual([b.text for b in self._flat_buttons(last_edit[3]["buttons"])], ["🧧 查看红包详情"])

    async def test_message_updated_button_only_refresh_on_not_modified(self):
        from telethon import errors as tg_errors

        mid = "rp_notmod"
        self._add_rp(mid, BOB, status="unopened", server="7601")
        await self.b.handle_event({"cursor": "50", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": BOB, "origin": "live"}})
        bridged = self.b.bot.sent[-1]

        orig_edit = self.b.bot.edit_message
        btn_only_calls = []

        async def flaky_edit(chat, msg_id, text=None, **kw):
            if text is not None:
                raise tg_errors.MessageNotModifiedError(request=None)
            btn_only_calls.append((chat, msg_id, kw.get("buttons")))
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = flaky_edit
        try:
            await self.b.handle_event({"cursor": "51", "kind": "message.updated",
                                       "data": {"messageId": mid, "threadId": BOB, "change": "payment_status_changed"}})
            self.assertEqual(len(btn_only_calls), 1)
            self.assertEqual(btn_only_calls[0][1], bridged.id)
            self.assertEqual([b.text for b in self._flat_buttons(btn_only_calls[0][2])], ["🧧 拆红包", "📋 查看详情"])
        finally:
            self.b.bot.edit_message = orig_edit


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class RedPacketWebAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:TEST_RP_TOKEN"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.daemon.avatar_refreshed.extend([BOB, ALICE])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()
        assert self.b.web_app is not None
        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.daemon.add_contact(BOB, "小王", relation="friend")
        self.daemon.add_contact(ALICE, "老李", relation="friend")
        self.daemon.group_members[ROOM] = [
            {"id": "wxid_me", "displayName": "我"},
            {"id": BOB, "displayName": "小王"},
            {"id": ALICE, "displayName": "老李"},
        ]
        self.daemon.add_message("init_room", ROOM, "大家好", sender=BOB)
        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": "init_room", "threadId": ROOM, "origin": "live"}})
        self.room_chat = self.b.store.chat_for_thread(ROOM)

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def _flat_buttons(buttons) -> list:
        return [btn for row in (buttons or []) for btn in row]

    async def test_shell_links_auth_inspect_more_and_avatar_whitelist(self):
        from bridge.webapp.auth import make_red_packet_sig

        mid = "rp_web_1"
        self.daemon.add_message(
            mid, ROOM, body="", type_=49, appMessageType=2001, direction="incoming", sender=BOB, server="8101",
            summary={"kind": "red_packet", "scene": "ordinary", "status": "unopened", "greeting": "新春快乐"},
        )
        await self.b.handle_event({"cursor": "2", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        rpid = self.b.store.find_red_packet_id(mid, ROOM, "8101")
        self.assertIsNotNone(rpid)
        assert rpid is not None

        # Link formats (Mini App startapp vs signed URL)
        app_link = self.b.web_app.red_packet_link(rpid)
        self.assertEqual(app_link, f"https://t.me/mybot/app?startapp=p_{rpid}")
        self.b.web_app.app_name = ""
        signed_link = self.b.web_app.red_packet_link(rpid)
        sig = make_red_packet_sig(rpid, self.bot_token)
        self.assertEqual(signed_link, f"https://example.com/wxcall/red-packet/{rpid}?sig={sig}")
        self.b.web_app.app_name = "app"

        # Shell via ?tgWebAppStartParam=p_<rpid> and direct /red-packet/<rpid>
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=p_{rpid}") as r:
            self.assertEqual(r.status, 200)
            csp = r.headers.get("Content-Security-Policy", "")
            self.assertIn("default-src 'none'", csp)
            self.assertIn("connect-src 'self'", csp)
            html = await r.text()
            self.assertIn(rpid, html)

        # Auth checks: no auth 403, wrong owner 403, bad eid 404
        async with self.http.post(f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect"}) as r:
            self.assertEqual(r.status, 403)
        wrong_init = _make_init_data(self.bot_token, 555)
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "initData": wrong_init},
        ) as r:
            self.assertEqual(r.status, 403)
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/red-packet/unknown123456789/data", json={"action": "inspect", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 404)

        # Inspect falls back to local senderId when senderUsername omitted & whitelists avatars
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "wishing": None,
            "detail": None,
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertEqual(body["view"]["senderUsername"], BOB)
            self.assertEqual(body["fallbackGreeting"], "新春快乐")
            ticket = body["ticket"]
            self.assertTrue(ticket)

        # Invalid pagination on `more` returns 400
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "more", "offset": 11, "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 400)

        # `detail` returns page 1 and whitelists ALICE
        self.daemon.red_packet_details[(mid, 0, "")] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "senderUsername": BOB,
            "wishing": "新春快乐",
            "detail": {
                "amountCents": 0,
                "receivedCount": 1,
                "receivedAmountCents": 500,
                "totalCount": 3,
                "totalAmountCents": 0,
                "records": [{"recipientName": "老李", "recipientUsername": ALICE, "amountCents": 500}],
                "nextOffset": 1,
                "beforeTimestamp": "cur1",
            },
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "detail", "sig": sig},
        ) as r:
            self.assertEqual(r.status, 200)
            det_body = await r.json()
            self.assertEqual(det_body["view"]["detail"]["records"][0]["recipientName"], "老李")

        # Avatar proxy enforces ticket and allowlist
        async with self.http.get(f"{self.base}/red-packet/{rpid}/avatar/{BOB}?ticket=bad") as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(f"{self.base}/red-packet/{rpid}/avatar/wxid_stranger?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(f"{self.base}/red-packet/{rpid}/avatar/{BOB}?ticket={ticket}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/red-packet/{rpid}/avatar/{ALICE}?ticket={ticket}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)

    async def test_webapp_open_cross_surface_sync_busy_unknown_and_restore(self):
        mid = "rp_web_sync"
        self.daemon.add_message(
            mid, ROOM, body="", type_=49, appMessageType=2001, direction="incoming", sender=BOB, server="8201",
            summary={"kind": "red_packet", "scene": "ordinary", "status": "unopened", "greeting": "抢抢抢"},
        )
        await self.b.handle_event({"cursor": "10", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        rpid = self.b.store.find_red_packet_id(mid, ROOM, "8201")
        assert rpid is not None
        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Shared busy lock returns 409
        self.b._red_packet_busy.add(mid)
        try:
            async with self.http.post(
                f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
            ) as r:
                self.assertEqual(r.status, 409)
        finally:
            self.b._red_packet_busy.discard(mid)

        # 2) Pre-send 502 red_packet_status_unavailable -> 502 error, NOT uncertain
        self.daemon.red_packet_open_errors[mid] = (502, "red_packet_status_unavailable")
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 502)
            self.assertNotIn(mid, self.b._red_packet_uncertain)

        # 3) Post-send timeout -> 200 with outcome=unknown AND cross-surface switches Telegram buttons to [刷新状态, 查看详情]
        self.daemon.red_packet_open_errors[mid] = httpx.ReadTimeout("drop")
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertEqual(body["openResult"]["outcome"], "unknown")
        self.assertIn(mid, self.b._red_packet_uncertain)
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([b.text for b in self._flat_buttons(last_edit[3]["buttons"])], ["🔄 刷新状态", "📋 查看详情"])

        # 4) Subsequent inspect confirming canOpen=True clears uncertain AND restores [拆红包, 查看详情] on Telegram
        self.daemon.red_packet_open_errors.pop(mid)
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "senderUsername": BOB,
            "wishing": "抢抢抢",
            "detail": None,
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
        await asyncio.sleep(0.05)
        self.assertNotIn(mid, self.b._red_packet_uncertain)
        restored_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([b.text for b in self._flat_buttons(restored_edit[3]["buttons"])], ["🧧 拆红包", "📋 查看详情"])

        # 5) Mini App `open` succeeding (`done`) updates Telegram message to 已领取 + [查看红包详情]
        self.daemon.red_packet_open_results[mid] = {
            "messageId": mid,
            "outcome": "done",
            "sent": True,
            "kind": "lucky_draw",
            "redPacketStatus": "opened",
            "senderName": "小王",
            "senderUsername": BOB,
            "wishing": "抢抢抢",
            "systemMessage": "你领取了小王的红包",
            "detail": {
                "amountCents": 666,
                "receivedCount": 1,
                "receivedAmountCents": 666,
                "totalCount": 3,
                "totalAmountCents": 1000,
                "changeWording": "已存入零钱",
                "records": [{"recipientName": "我", "recipientUsername": "wxid_me", "amountCents": 666}],
                "nextOffset": None,
                "beforeTimestamp": None,
            },
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            done_body = await r.json()
            self.assertEqual(done_body["openResult"]["outcome"], "done")
            self.assertEqual(done_body["openResult"]["detail"]["amountCents"], 666)
        done_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id and e[2] is not None)
        self.assertIn("已领取", done_edit[2])
        self.assertEqual([b.text for b in self._flat_buttons(done_edit[3]["buttons"])], ["🧧 查看红包详情"])

    def test_red_packet_html_is_self_contained_and_xss_safe(self):
        import re

        from bridge.web import load_text

        html = load_text("red_packet.html")
        self.assertIn('nonce="__NONCE__"', html)
        self.assertIn("__CFG__", html)
        # Zero innerHTML / insertAdjacentHTML usage in script to prevent XSS from WeChat strings.
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("insertAdjacentHTML", html)
        # No external URLs except the standard SVG XML namespace.
        urls = re.findall(r"https?://[^\s'\"<>]+", html)
        self.assertTrue(all(u == "http://www.w3.org/2000/svg" for u in urls), urls)


if __name__ == "__main__":
    unittest.main()
