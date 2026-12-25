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
from unittest import mock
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

    def test_store_red_packet_claimed_cents_persistence_and_migration(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            # Simulate a pre-existing DB whose red_packets table lacks `claimed_cents`.
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE red_packets (
                    id         TEXT PRIMARY KEY,
                    wx_msg     TEXT NOT NULL UNIQUE,
                    wx_thread  TEXT NOT NULL,
                    wx_server  TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                INSERT INTO red_packets(id, wx_msg, wx_thread, wx_server, created_at)
                VALUES('LegacyRpId000001', 'mid_old', 'wxid_bob', '8001', 1700000000);
            """)
            conn.commit()
            conn.close()

            st = Store(db_path)
            try:
                self.assertEqual(st.get_red_packet_claimed_cents("mid_old", "wxid_bob", "8001"), 0)
                st.set_red_packet_claimed_cents("mid_old", 888, wx_thread="wxid_bob", wx_server="8001")
                self.assertEqual(st.get_red_packet_claimed_cents("mid_old", "wxid_bob", "8001"), 888)
                self.assertEqual(st.get_red_packet_inline_msg("mid_old", "wxid_bob", "8001"), "")
                st.set_red_packet_inline_msg("mid_old", '{"v":64,"dc_id":2,"owner_id":999,"id":77,"access_hash":88}', wx_thread="wxid_bob", wx_server="8001")
                self.assertIn('"id":77', st.get_red_packet_inline_msg("mid_old", "wxid_bob", "8001"))
                rec = st.get_red_packet("LegacyRpId000001")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["claimed_cents"], 888)
                self.assertIn('"id":77', rec["inline_msg_json"])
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
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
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

        # 2) Direct incoming unopened (pure Bot) -> [拆红包] / [查看详情] stacked in 2 rows
        m_in = self._add_rp("rp_in", BOB, status="unopened", server="7102")
        btns = await self.b._red_packet_buttons(m_in)
        self.assertEqual([[b.text for b in row] for row in btns], [["🧧 拆红包"], ["📋 查看详情"]])
        self.assertTrue(self._btn_data(btns[0][0]).startswith(b"rpo:"))
        self.assertTrue(self._btn_data(btns[1][0]).startswith(b"rpv:"))
        self.assertLessEqual(len(self._btn_data(btns[0][0])), 64)

        # 3) Direct incoming with status == "unknown" -> still openable
        m_unk = self._add_rp("rp_unk", BOB, status="unknown", server="7103")
        btns_unk = await self.b._red_packet_buttons(m_unk)
        self.assertEqual([[b.text for b in row] for row in btns_unk], [["🧧 拆红包"], ["📋 查看详情"]])

        # 4) Direct outgoing -> view-only
        m_out_direct = self._add_rp("rp_out_d", BOB, status="unopened", direction="outgoing", server="7104")
        btns_od = await self.b._red_packet_buttons(m_out_direct)
        self.assertEqual([[b.text for b in row] for row in btns_od], [["🧧 查看红包详情"]])

        # 5) Group outgoing (lucky draw sent by self) -> openable!
        m_out_grp = self._add_rp("rp_out_g", ROOM, status="unopened", direction="outgoing", server="7105")
        btns_og = await self.b._red_packet_buttons(m_out_grp)
        self.assertEqual([[b.text for b in row] for row in btns_og], [["🧧 拆红包"], ["📋 查看详情"]])

        # 6) Exclusive red packet for someone else vs for self
        m_excl_other = self._add_rp("rp_ex_o", ROOM, status="unopened", recipient_id=ALICE, server="7106")
        self.assertEqual([[b.text for b in row] for row in await self.b._red_packet_buttons(m_excl_other)], [["🧧 查看红包详情"]])
        m_excl_me = self._add_rp("rp_ex_m", ROOM, status="unopened", recipient_id="wxid_me", server="7107")
        self.assertEqual([[b.text for b in row] for row in await self.b._red_packet_buttons(m_excl_me)], [["🧧 拆红包"], ["📋 查看详情"]])

        # 7) Settled (opened / all_opened / expired) -> view-only
        for st in ("opened", "all_opened", "expired"):
            m_st = self._add_rp(f"rp_{st}", ROOM, status=st, server=f"71{st}")
            self.assertEqual([[b.text for b in row] for row in await self.b._red_packet_buttons(m_st)], [["🧧 查看红包详情"]])

        # 8) With web_app enabled -> [拆红包] stays inline callback, [查看详情] / [查看红包详情] become URL buttons
        async def _noop():
            return None
        self.b.web_app = SimpleNamespace(
            red_packet_link=lambda rpid: f"https://t.me/mybot/app?startapp=p_{rpid}",
            stop=_noop,
        )
        btns_web = await self.b._red_packet_buttons(m_in)
        self.assertEqual([[b.text for b in row] for row in btns_web], [["🧧 拆红包"], ["📋 查看详情"]])
        self.assertTrue(self._btn_data(btns_web[0][0]).startswith(b"rpo:"))
        self.assertIsNotNone(self._btn_url(btns_web[1][0]))
        self.assertIn("?startapp=p_", self._btn_url(btns_web[1][0]))

        # 9) Uncertain state -> [刷新状态] / [查看详情] stacked in 2 rows (hides 拆红包)
        self.b._red_packet_uncertain.add("rp_in")
        btns_unc = await self.b._red_packet_buttons(m_in)
        self.assertEqual([[b.text for b in row] for row in btns_unc], [["🔄 刷新状态"], ["📋 查看详情"]])
        self.assertTrue(self._btn_data(btns_unc[0][0]).startswith(b"rpr:"))
        self.assertIn("?startapp=p_", self._btn_url(btns_unc[1][0]))

    async def test_one_click_open_done_syncs_message_and_replies_with_receipt(self):
        # Plain-text fallback when card rendering returns None keeps text status updates and compact receipt reply
        # without noisy `已存入零钱` boilerplate.
        long_mid = "bXNnXzA6TXNnXzAxMjM0NTY3ODlhYmNkZWYwMTIzNDU2Nzg5YWJjZGVmOjAwMDAx"
        self._add_rp(long_mid, ROOM, status="unopened", greeting="发个红包", server="7201")
        async def _noop():
            return None
        self.b.web_app = SimpleNamespace(
            red_packet_link=lambda rpid: f"https://t.me/mybot/app?startapp=p_{rpid}",
            stop=_noop,
        )
        with mock.patch("bridge.cards.render_red_packet_card", return_value=None):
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
        # Reply card shows claimed amount, progress, and Mini App full-detail button, without noisy `已存入零钱`.
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), bridged.id)
        self.assertIn("¥8.88", reply.text)
        self.assertNotIn("已存入零钱", reply.text)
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
        view_cb = self._btn_data(bridged.kwargs["buttons"][1][0])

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

        # message.updated (payment_status_changed from phone) updates original bridged message card/text & buttons
        self.daemon.messages[mid]["summary"]["status"] = "expired"
        await self.b.handle_event({"cursor": "31", "kind": "message.updated",
                                   "data": {"messageId": mid, "threadId": ROOM, "change": "payment_status_changed"}})
        upd_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        if upd_edit[3].get("file") is not None:
            import io
            from PIL import Image
            upd_edit[3]["file"].seek(0)
            with Image.open(io.BytesIO(upd_edit[3]["file"].read())) as im:
                self.assertEqual(im.getpixel((6, 6)), (175, 110, 42))
        else:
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

        # 403 insufficient_scope & 404 not_found
        self.daemon.red_packet_open_errors[mid] = (403, "insufficient_scope")
        ev_403 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_403)
        self.assertIn("admin", self.b.bot.sent[-1].text)

        self.daemon.red_packet_open_errors[mid] = (404, "not_found")
        ev_404 = _CallbackEvent(999, open_cb, chat_id=self.bob_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_404)
        self.assertIn("找不到该红包记录", self.b.bot.sent[-1].text)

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
        self.assertIn("派完了", ev_settled.answers[-1][0])
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        if last_edit[3].get("file") is not None:
            import io
            from PIL import Image
            last_edit[3]["file"].seek(0)
            with Image.open(io.BytesIO(last_edit[3]["file"].read())) as im:
                self.assertEqual(im.getpixel((6, 6)), (175, 110, 42))
        else:
            self.assertIn("派完了", self.b.bot.sent[-1].text)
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

    async def test_red_packet_card_mode_send_open_in_place_and_zero_extra_reply(self):
        import io
        from PIL import Image
        from telethon import errors as tg_errors
        from bridge import cards

        if not cards._font_paths()[3]:
            self.skipTest("CJK font unavailable in environment")

        # 1) Bridging a red packet with link_card_images=True sends a bright orange PNG card with header-only caption.
        mid = "rp_card_1"
        self._add_rp(mid, ROOM, status="unopened", greeting="恭喜发财，大吉大利", server="8801")
        await self.b.handle_event({"cursor": "90", "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        self.assertIsNotNone(bridged.file)
        self.assertEqual(getattr(bridged.file, "name", ""), "red-packet-card.png")
        self.assertNotIn("微信红包", bridged.kwargs.get("caption") or "")
        self.assertIn("小王", bridged.kwargs.get("caption") or "")
        bridged.file.seek(0)
        with Image.open(io.BytesIO(bridged.file.read())) as im_before:
            self.assertEqual(im_before.getpixel((6, 6)), (235, 147, 56))
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])

        # 2) Opening via one-click callback replaces photo in place (dark ochre), persists claimed_cents,
        #    updates buttons to [查看红包详情], answers toast with amount, and sends ZERO extra reply message!
        sent_count_before_open = len(self.b.bot.sent)
        self.daemon.red_packet_open_results[mid] = {
            "messageId": mid,
            "outcome": "done",
            "sent": True,
            "kind": "lucky_draw",
            "redPacketStatus": "opened",
            "senderName": "小王",
            "wishing": "恭喜发财，大吉大利",
            "detail": {
                "amountCents": 888,
                "receivedCount": 1,
                "totalCount": 3,
                "changeWording": "已存入零钱，可直接消费",
                "records": [],
            },
        }
        ev = _CallbackEvent(999, open_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev)
        self.assertEqual(len(self.b.bot.sent), sent_count_before_open)
        self.assertIn("¥8.88", ev.answers[-1][0])
        self.assertEqual(self.b.store.get_red_packet_claimed_cents(mid, ROOM, "8801"), 888)
        media_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id and e[3].get("file") is not None)
        self.assertEqual([b.text for b in self._flat_buttons(media_edit[3]["buttons"])], ["🧧 查看红包详情"])
        f_after = media_edit[3]["file"]
        f_after.seek(0)
        after_bytes = f_after.read()
        with Image.open(io.BytesIO(after_bytes)) as im_after:
            self.assertEqual(im_after.getpixel((6, 6)), (175, 110, 42))

        # 3) Subsequent message.updated keeps the persisted ¥8.88 on the dark-ochre card!
        self.daemon.messages[mid]["summary"]["status"] = "opened"
        await self.b.handle_event({"cursor": "91", "kind": "message.updated",
                                   "data": {"messageId": mid, "threadId": ROOM, "change": "payment_status_changed"}})
        upd_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id and e[3].get("file") is not None)
        f_upd = upd_edit[3]["file"]
        f_upd.seek(0)
        self.assertEqual(f_upd.read(), after_bytes)

        # 4) Legacy plain-text red packet message (where Telegram rejects media edit) cleanly falls back to text edit
        #    and compact receipt reply WITHOUT "已存入零钱".
        mid_legacy = "rp_legacy_txt"
        self._add_rp(mid_legacy, BOB, status="unopened", server="8802")
        with mock.patch("bridge.cards.render_red_packet_card", return_value=None):
            await self.b.handle_event({"cursor": "92", "kind": "message.committed",
                                       "data": {"messageId": mid_legacy, "threadId": BOB, "origin": "live"}})
        legacy_msg = self.b.bot.sent[-1]
        self.assertIsNone(legacy_msg.file)
        legacy_cb = self._btn_data(legacy_msg.kwargs["buttons"][0][0])

        orig_edit = self.b.bot.edit_message

        async def reject_media_on_legacy(chat, msg_id, text=None, **kw):
            if msg_id == legacy_msg.id and kw.get("file") is not None:
                raise tg_errors.BadRequestError(request=None, message="There is no media in the message to edit")
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = reject_media_on_legacy
        self.daemon.red_packet_open_results[mid_legacy] = {
            "messageId": mid_legacy,
            "outcome": "done",
            "sent": True,
            "kind": "direct",
            "redPacketStatus": "opened",
            "senderName": "小王",
            "detail": {
                "amountCents": 520,
                "changeWording": "已存入零钱，可直接消费",
                "records": [],
            },
        }
        try:
            ev_leg = _CallbackEvent(999, legacy_cb, chat_id=self.bob_chat, msg_id=legacy_msg.id)
            await self.b.on_bot_callback(ev_leg)
        finally:
            self.b.bot.edit_message = orig_edit
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), legacy_msg.id)
        self.assertIn("¥5.20", reply.text)
        self.assertNotIn("已存入零钱", reply.text)

    async def test_outgoing_red_packet_right_aligned_via_inline_and_in_place_updates(self):
        import io
        from PIL import Image
        from telethon import errors as tg_errors
        from telethon.tl import types
        from bridge import cards
        from tests.fakes import tg_event

        if not cards._font_paths()[3]:
            self.skipTest("CJK font unavailable in environment")

        # Wire inline query + inline feedback + echo check (must never loop back to WeChat!)
        self.b.bot.inline_handler = self.b.on_bot_inline_query
        self.b.bot.inline_send_handler = self.b.on_bot_inline_send
        self.b.user.inline_bot = self.b.bot
        self.b.user.inline_sender_id = self.b.owner_id
        async def _noop():
            return None

        self.b.web_app = SimpleNamespace(
            red_packet_link=lambda rpid: f"https://t.me/mybot/app?startapp=p_{rpid}",
            stop=_noop,
        )

        async def echo_user_send(sent_obj):
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, sent_obj.message,
                media=sent_obj.media, media_uid=sent_obj._media_uid,
                via_bot_id=sent_obj.via_bot_id,
            ))

        self.b.user.on_send = echo_user_send

        # 1) Outgoing 1:1 red packet -> sent via user inline (right-aligned, no `我 (手机端)` caption, zero WeChat echo)
        sends_before = len(self.daemon.sends)
        mid_direct = "rp_out_right_1"
        self._add_rp(mid_direct, BOB, status="unopened", direction="outgoing", greeting="新年快乐", server="8901")
        await self.b.handle_event({"cursor": "95", "kind": "message.committed",
                                   "data": {"messageId": mid_direct, "threadId": BOB, "origin": "live"}})
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertEqual(len(self.b.user.inline_sent), 1)
        u_msg = self.b.user.inline_sent[-1]
        self.assertEqual(u_msg.chat, self.bob_chat)
        self.assertEqual(u_msg.kwargs.get("caption"), "")
        self.assertIsNotNone(self.b.store.get_red_packet_inline_msg(mid_direct, BOB, "8901"))
        self.assertTrue(bool(self.b.store.get_red_packet_inline_msg(mid_direct, BOB, "8901")))

        # Recipient claims on WeChat -> message.updated edits the right-aligned inline card via EditInlineBotMessageRequest!
        self.daemon.messages[mid_direct]["summary"]["status"] = "opened"
        await self.b.handle_event({"cursor": "96", "kind": "message.updated",
                                   "data": {"messageId": mid_direct, "threadId": BOB, "change": "payment_status_changed"}})
        self.assertEqual(len(self.b.bot.inline_edits), 1)
        ie = self.b.bot.inline_edits[-1]
        with Image.open(io.BytesIO(ie["uploaded_bytes"])) as im_settled:
            self.assertEqual(im_settled.getpixel((6, 6)), (175, 110, 42))
        self.assertEqual(
            [[b.text for b in row.buttons] for row in ie["reply_markup"].rows],
            [["🧧 查看红包详情"]],
        )

        # 2) Outgoing group lucky-draw red packet -> right-aligned with [拆红包] + [查看详情];
        #    clicking [拆红包] via UpdateInlineBotCallbackQuery (chat_id=None, msg_id=None, inline msg_id) updates card in place!
        mid_grp = "rp_out_right_grp"
        self._add_rp(mid_grp, ROOM, status="unopened", direction="outgoing", greeting="发红包啦", server="8902")
        await self.b.handle_event({"cursor": "97", "kind": "message.committed",
                                   "data": {"messageId": mid_grp, "threadId": ROOM, "origin": "live"}})
        u_grp = self.b.user.inline_sent[-1]
        open_cb_bytes = self._btn_data(u_grp.kwargs["reply_markup"].rows[0].buttons[0])
        self.daemon.red_packet_open_results[mid_grp] = {
            "messageId": mid_grp,
            "outcome": "done",
            "sent": True,
            "kind": "lucky_draw",
            "redPacketStatus": "opened",
            "senderName": "我",
            "detail": {"amountCents": 666, "records": []},
        }
        bot_sent_before = len(self.b.bot.sent)
        inline_id = types.InputBotInlineMessageID64(dc_id=2, owner_id=999, id=77777, access_hash=88888)
        ev_inline = SimpleNamespace(
            sender_id=999,
            data=open_cb_bytes,
            chat_id=None,
            message_id=None,
            msg_id=None,
            original_update=types.UpdateInlineBotCallbackQuery(
                query_id=1, user_id=999, msg_id=inline_id, chat_instance=1, data=open_cb_bytes,
            ),
            answers=[],
        )
        async def _ans(text="", alert=False):
            ev_inline.answers.append((text, alert))
        ev_inline.answer = _ans
        await self.b.on_bot_callback(ev_inline)
        self.assertEqual(len(self.b.bot.sent), bot_sent_before)  # zero extra reply message!
        self.assertIn("¥6.66", ev_inline.answers[-1][0])
        self.assertEqual(self.b.store.get_red_packet_claimed_cents(mid_grp, ROOM, "8902"), 666)
        self.assertEqual(self.b.bot.inline_edits[-1]["id"], inline_id)
        with Image.open(io.BytesIO(self.b.bot.inline_edits[-1]["uploaded_bytes"])) as im_g:
            self.assertEqual(im_g.getpixel((6, 6)), (175, 110, 42))

        # 3) Without /setinlinefeedback (no inline_msg_id captured) on outgoing 1:1 red packet ->
        #    message.updated falls back to self.user.edit_message with dark-ochre card + clickable detail link!
        self.b.bot.inline_send_handler = None
        mid_nofb = "rp_out_right_nofb"
        self._add_rp(mid_nofb, BOB, status="unopened", direction="outgoing", greeting="无反馈模式", server="8903")
        await self.b.handle_event({"cursor": "98", "kind": "message.committed",
                                   "data": {"messageId": mid_nofb, "threadId": BOB, "origin": "live"}})
        u_nofb = self.b.user.inline_sent[-1]
        self.assertEqual(self.b.store.get_red_packet_inline_msg(mid_nofb, BOB, "8903"), "")
        self.daemon.messages[mid_nofb]["summary"]["status"] = "opened"
        await self.b.handle_event({"cursor": "99", "kind": "message.updated",
                                   "data": {"messageId": mid_nofb, "threadId": BOB, "change": "payment_status_changed"}})
        u_edit = next(e for e in reversed(self.b.user.edited) if e[1] == u_nofb.id and e[3].get("file") is not None)
        u_edit[3]["file"].seek(0)
        with Image.open(io.BytesIO(u_edit[3]["file"].read())) as im_nf:
            self.assertEqual(im_nf.getpixel((6, 6)), (175, 110, 42))
        self.assertIn("https://t.me/mybot/app?startapp=p_", u_edit[2] or "")

        # 4) When /setinline is disabled (BotInlineDisabledError), outgoing red packet falls back cleanly to self.bot!
        self.b.user.inline_error = tg_errors.BotInlineDisabledError(request=None)
        mid_fb = "rp_out_fb_bot"
        self._add_rp(mid_fb, BOB, status="unopened", direction="outgoing", greeting="降级测试", server="8904")
        await self.b.handle_event({"cursor": "100", "kind": "message.committed",
                                   "data": {"messageId": mid_fb, "threadId": BOB, "origin": "live"}})
        bot_fb = self.b.bot.sent[-1]
        self.assertEqual(getattr(bot_fb.file, "name", ""), "red-packet-card.png")
        self.assertIn("手机端", bot_fb.kwargs.get("caption") or "")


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
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.daemon.avatar_refreshed.extend([BOB, ALICE])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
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
        self.assertEqual(self.b.store.get_red_packet_claimed_cents(mid, ROOM, "8102"), 666)
        if done_edit[3].get("file") is not None:
            import io
            from PIL import Image
            done_edit[3]["file"].seek(0)
            with Image.open(io.BytesIO(done_edit[3]["file"].read())) as im:
                self.assertEqual(im.getpixel((6, 6)), (175, 110, 42))
        else:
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


class RedPacketReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:REVIEW_RP_TOKEN"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.daemon.avatar_refreshed.extend([BOB, ALICE, "wxid_page2"])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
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
    def _flat(buttons) -> list:
        return [btn for row in (buttons or []) for btn in row]

    @staticmethod
    def _btn_data(btn) -> bytes:
        if hasattr(btn, "type") and hasattr(btn.type, "data"):
            return btn.type.data
        if hasattr(btn, "button") and hasattr(btn.button, "data"):
            return btn.button.data
        return btn.data

    async def _deliver_rp(self, mid: str, *, status: str = "unopened", server: str = "9501"):
        self.daemon.add_message(
            mid, ROOM, body="", type_=49, appMessageType=2001, direction="incoming", sender=BOB, server=server,
            summary={"kind": "red_packet", "scene": "ordinary", "status": status, "greeting": "发红包"},
        )
        await self.b.handle_event({"cursor": server, "kind": "message.committed",
                                   "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        bridged = self.b.bot.sent[-1]
        rpid = self.b.store.find_red_packet_id(mid, ROOM, server)
        assert rpid is not None
        return bridged, rpid

    async def test_uncertain_guard_blocks_duplicate_open_on_both_bot_and_webapp(self):
        mid = "rp_c1_unc"
        bridged, rpid = await self._deliver_rp(mid, server="9501")
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])
        self.b._red_packet_uncertain.add(mid)

        # Bot callback refuses to issue POST /open while uncertain.
        ev = _CallbackEvent(999, open_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev)
        self.assertEqual(self.daemon.red_packet_opens, [])
        self.assertTrue(ev.answers[-1][1])
        self.assertIn("刷新状态", ev.answers[-1][0])

        # Mini App `action=open` also refuses to issue POST /open while uncertain.
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertEqual(body["openResult"]["outcome"], "unknown")
        self.assertEqual(self.daemon.red_packet_opens, [])

    async def test_daemon_down_during_open_timeout_and_presend_503_never_crashes_or_strips_open(self):
        mid = "rp_c2_down"
        bridged, rpid = await self._deliver_rp(mid, server="9502")
        open_cb = self._btn_data(bridged.kwargs["buttons"][0][0])
        owner_init = _make_init_data(self.bot_token, 999)

        # Make wx.message(mid) ALSO fail with ReadTimeout (simulating hung daemon)
        orig_handler = self.daemon.handler

        def failing_msg_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith(f"/messages/{mid}"):
                raise httpx.ReadTimeout("daemon hung on message get")
            return orig_handler(request)

        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(failing_msg_handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )

        # 1) Pre-send 503 service_stopping when wx.message also fails -> MUST preserve [拆红包]
        self.daemon.red_packet_open_errors[mid] = (503, "service_stopping")
        ev_503 = _CallbackEvent(999, open_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_503)
        self.assertNotIn(mid, self.b._red_packet_uncertain)
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([b.text for b in self._flat(last_edit[3]["buttons"])], ["🧧 拆红包", "📋 查看详情"])

        # 2) Mini App open hitting ReadTimeout while wx.message ALSO times out ->
        #    MUST return 200 unknown (NOT 500) AND cross-surface update Telegram bridged buttons to [刷新状态, 查看详情]
        self.daemon.red_packet_open_errors[mid] = httpx.ReadTimeout("open timeout")
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertEqual(body["openResult"]["outcome"], "unknown")
        self.assertIn(mid, self.b._red_packet_uncertain)
        unc_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([b.text for b in self._flat(unc_edit[3]["buttons"])], ["🔄 刷新状态", "📋 查看详情"])

        # 3) Bot open hitting ReadTimeout while wx.message ALSO times out -> does not crash, answers & warns
        self.b._red_packet_uncertain.discard(mid)
        ev_to = _CallbackEvent(999, open_cb, chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_to)
        self.assertIn(mid, self.b._red_packet_uncertain)
        self.assertTrue(ev_to.answers)
        self.assertIn("未收到微信回执", self.b.bot.sent[-1].text)
        unc_edit2 = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([[b.text for b in row] for row in unc_edit2[3]["buttons"]], [["🔄 刷新状态"], ["📋 查看详情"]])

    async def test_uncertain_not_cleared_when_inspect_cannot_confirm_openable_or_detail_only(self):
        mid = "rp_c3_keep"
        bridged, rpid = await self._deliver_rp(mid, server="9503")
        owner_init = _make_init_data(self.bot_token, 999)
        self.b._red_packet_uncertain.add(mid)

        # Cover inspect returning unknown + canOpen=False MUST NOT clear uncertain!
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unknown",
            "canOpen": False,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "detail": None,
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
        await asyncio.sleep(0.02)
        self.assertIn(mid, self.b._red_packet_uncertain)

        # Bot `rpr:` returning unknown + canOpen=False ALSO must keep uncertain!
        ev_rpr = _CallbackEvent(999, f"rpr:{rpid}".encode(), chat_id=self.room_chat, msg_id=bridged.id)
        await self.b.on_bot_callback(ev_rpr)
        self.assertIn(mid, self.b._red_packet_uncertain)
        last_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id)
        self.assertEqual([b.text for b in self._flat(last_edit[3]["buttons"])], ["🔄 刷新状态", "📋 查看详情"])

        # Pure-Bot `rp_refresh` with detail=True MUST NOT clear uncertain!
        self.daemon.red_packet_details[(mid, 0, "")] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unknown",
            "canOpen": False,
            "canViewDetails": True,
            "isSender": False,
            "senderName": "小王",
            "detail": {"amountCents": 0, "receivedCount": 1, "receivedAmountCents": 100, "totalCount": 3, "totalAmountCents": 0, "records": []},
        }
        tok = self.b._make_ui_token({"action": "rp_refresh", "mid": mid, "rpid": rpid, "detail": True, "can_open": True})
        ev_ref = _CallbackEvent(999, tok, chat_id=self.room_chat, msg_id=9999)
        await self.b.on_bot_callback(ev_ref)
        self.assertIn(mid, self.b._red_packet_uncertain)
        # Detail card must NOT show [拆红包] while uncertain!
        _, ref_kw = ev_ref.edits[-1]
        self.assertNotIn("🧧 拆红包", [b.text for b in self._flat(ref_kw.get("buttons"))])

    async def test_non_bridged_rpr_settled_and_pure_bot_settled_and_refresh_buttons(self):
        # Switch to pure-Bot mode (no web_app) for pure-Bot card tests
        saved_web_app = self.b.web_app
        self.b.web_app = None
        try:
            mid = "rp_i1_i3_i5"
            bridged, rpid = await self._deliver_rp(mid, server="9504")

            # 1) Important #1: `rpr:` on a non-bridged card when settled replaces buttons with view-only (NOT [拆红包])
            non_bridged_msg_id = bridged.id + 50
            self.b._red_packet_uncertain.add(mid)
            self.daemon.red_packet_views[mid] = {
                "messageId": mid,
                "kind": "lucky_draw",
                "redPacketStatus": "all_opened",
                "canOpen": False,
                "canViewDetails": True,
                "isSender": False,
                "senderName": "小王",
                "statusMessage": "手慢了，红包派完了",
                "detail": None,
            }
            ev_nb = _CallbackEvent(999, f"rpr:{rpid}".encode(), chat_id=self.room_chat, msg_id=non_bridged_msg_id)
            await self.b.on_bot_callback(ev_nb)
            nb_edit = next(e for e in reversed(self.b.bot.edited) if e[1] == non_bridged_msg_id)
            self.assertEqual([b.text for b in self._flat(nb_edit[3]["buttons"])], ["🧧 查看红包详情"])

            # 2) Important #3: plain-text fallback `settled` with nextOffset attaches [查看领取详情], NOT [下一页];
            #    and `done` with detail=None also attaches [查看领取详情]
            with mock.patch("bridge.cards.render_red_packet_card", return_value=None):
                mid_s = "rp_i3_settled"
                bridged_s, rpid_s = await self._deliver_rp(mid_s, server="9505")
                self.daemon.red_packet_open_results[mid_s] = {
                    "messageId": mid_s,
                    "outcome": "settled",
                    "sent": False,
                    "redPacketStatus": "all_opened",
                    "statusMessage": "手慢了，红包派完了",
                    "detail": {
                        "amountCents": 0, "receivedCount": 11, "receivedAmountCents": 1000,
                        "totalCount": 20, "totalAmountCents": 2000,
                        "records": [{"recipientName": "老李", "amountCents": 100}],
                        "nextOffset": 11, "beforeTimestamp": "ts11",
                    },
                }
                ev_s = _CallbackEvent(999, f"rpo:{rpid_s}".encode(), chat_id=self.room_chat, msg_id=bridged_s.id)
                await self.b.on_bot_callback(ev_s)
                s_btns = [b.text for b in self._flat(self.b.bot.sent[-1].kwargs.get("buttons"))]
                self.assertEqual(s_btns, ["📋 查看领取详情"])

                mid_d = "rp_i3_done_nodet"
                bridged_d, rpid_d = await self._deliver_rp(mid_d, server="9506")
                self.daemon.red_packet_open_results[mid_d] = {
                    "messageId": mid_d,
                    "outcome": "done",
                    "sent": True,
                    "redPacketStatus": "opened",
                    "systemMessage": "你领取了小王的红包",
                    "detail": None,
                }
                ev_d = _CallbackEvent(999, f"rpo:{rpid_d}".encode(), chat_id=self.room_chat, msg_id=bridged_d.id)
                await self.b.on_bot_callback(ev_d)
                d_btns = [b.text for b in self._flat(self.b.bot.sent[-1].kwargs.get("buttons"))]
                self.assertEqual(d_btns, ["📋 查看领取详情"])

            # 3) Important #5: `rp_refresh` on unopened group detail card preserves [拆红包]
            mid_g = "rp_i5_grp"
            _, rpid_g = await self._deliver_rp(mid_g, server="9507")
            self.daemon.red_packet_details[(mid_g, 0, "")] = {
                "messageId": mid_g,
                "kind": "lucky_draw",
                "redPacketStatus": "unopened",
                "canOpen": False,  # qrydetailwxhb does not return canOpen=True
                "canViewDetails": True,
                "isSender": False,
                "senderName": "小王",
                "detail": {"amountCents": 0, "receivedCount": 1, "receivedAmountCents": 100, "totalCount": 3, "totalAmountCents": 0, "records": []},
            }
            tok_det = self.b._make_ui_token({"action": "rp_detail", "mid": mid_g, "rpid": rpid_g, "can_open": True})
            ev_det = _CallbackEvent(999, tok_det, chat_id=self.room_chat, msg_id=8888)
            await self.b.on_bot_callback(ev_det)
            det_btns = self._flat(ev_det.edits[-1][1]["buttons"])
            self.assertIn("🧧 拆红包", [b.text for b in det_btns])
            ref_tok = next(self._btn_data(b) for b in det_btns if b.text == "🔄 刷新")
            ev_ref = _CallbackEvent(999, ref_tok, chat_id=self.room_chat, msg_id=8888)
            await self.b.on_bot_callback(ev_ref)
            self.assertIn("🧧 拆红包", [b.text for b in self._flat(ev_ref.edits[-1][1]["buttons"])])
        finally:
            self.b.web_app = saved_web_app

    async def test_webapp_wx_offline_code_409_target_sync_more_pagination_and_all_refusals(self):
        mid = "rp_i2_i6"
        bridged, rpid = await self._deliver_rp(mid, server="9508")
        owner_init = _make_init_data(self.bot_token, 999)

        # Important #2: wx_ready == False returns 503 with code="auth_required"
        self.b.wx_ready = False
        try:
            async with self.http.post(
                f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
            ) as r:
                self.assertEqual(r.status, 503)
                body = await r.json()
                self.assertEqual(body.get("code"), "auth_required")
        finally:
            self.b.wx_ready = True

        # Important #6: Mini App 409 red_packet_target_unavailable when already settled syncs bridged TG message
        self.daemon.messages[mid]["summary"]["status"] = "expired"
        self.daemon.red_packet_open_errors[mid] = (409, "red_packet_target_unavailable")
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "open", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 409)
        upd = next(e for e in reversed(self.b.bot.edited) if e[1] == bridged.id and e[2] is not None)
        if upd[3].get("file") is not None:
            import io
            from PIL import Image
            upd[3]["file"].seek(0)
            with Image.open(io.BytesIO(upd[3]["file"].read())) as im:
                self.assertEqual(im.getpixel((6, 6)), (175, 110, 42))
        else:
            self.assertIn("已过期", upd[2])
        self.assertEqual([b.text for b in self._flat(upd[3]["buttons"])], ["🧧 查看红包详情"])

        # Valid `action=more` pagination & page-2 avatar allowlist
        mid_m = "rp_more_p2"
        _, rpid_m = await self._deliver_rp(mid_m, server="9509")
        self.daemon.red_packet_views[mid_m] = {
            "messageId": mid_m, "kind": "lucky_draw", "redPacketStatus": "all_opened",
            "canOpen": False, "canViewDetails": True, "isSender": False, "senderName": "小王",
            "statusMessage": "手慢了，红包派完了", "detail": None,
        }
        self.daemon.red_packet_details[(mid_m, 11, "cur_p2")] = {
            "messageId": mid_m, "kind": "lucky_draw", "redPacketStatus": "all_opened",
            "canOpen": False, "canViewDetails": True, "isSender": False, "senderName": "小王",
            "detail": {
                "amountCents": 0, "receivedCount": 12, "receivedAmountCents": 2000,
                "totalCount": 12, "totalAmountCents": 2000,
                "records": [{"recipientName": "二页同学", "recipientUsername": "wxid_page2", "amountCents": 188}],
                "nextOffset": None, "beforeTimestamp": None,
            },
        }
        async with self.http.post(
            f"{self.base}/red-packet/{rpid_m}/data", json={"action": "inspect", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            ins = await r.json()
            self.assertIsNone(ins["view"]["detail"])
            ticket = ins["ticket"]
        async with self.http.post(
            f"{self.base}/red-packet/{rpid_m}/data",
            json={"action": "more", "offset": 11, "beforeTimestamp": "cur_p2", "initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            mp = await r.json()
            self.assertEqual(mp["view"]["detail"]["records"][0]["recipientName"], "二页同学")
        async with self.http.get(f"{self.base}/red-packet/{rpid_m}/avatar/wxid_page2?ticket={ticket}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)

        # All 4 refusal variants produce specific messages
        from bridge.red_packets import describe_red_packet_refusal

        t_rn, h_rn = describe_red_packet_refusal("real_name_required", "需实名")
        self.assertIn("实名认证", t_rn)
        self.assertIn("需实名", h_rn)
        t_in, h_in = describe_red_packet_refusal("intercepted", "触发风控", 1001)
        self.assertIn("风控", t_in)
        self.assertIn("1001", h_in)
        t_ph, h_ph = describe_red_packet_refusal("phone_required", "请去手机端")
        self.assertIn("手机微信", t_ph)
        self.assertIn("请去手机端", h_ph)
        t_ot, h_ot = describe_red_packet_refusal("other", "余额异常", 4040)
        self.assertIn("拒绝", t_ot)
        self.assertIn("4040", h_ot)

    def test_red_packet_html_presend_auth_required_and_cover_error_and_nodetail_open(self):
        from bridge.web import load_text

        html = load_text("red_packet.html")
        # Important #2: frontend pre-send check recognizes auth_required
        self.assertIn("auth_required", html)
        # Important #4: doOpen clears stale openResult; cover renders actionError independently and opened without detail
        self.assertIn("state.openResult = null", html)
        self.assertIn("settledStatusLabel(v, false)", html)
        self.assertIn("settledStatusLabel(v, true)", html)
        self.assertIn("status === 'opened'", html)
        self.assertNotIn("} else if (state.actionError)", html)
        # Cover/detail UI never dumps raw English WeChat status/wallet boilerplate (`sent you a Red Packet`,
        # `Red Packet transferred to Wallet`, `Opened Red Packet from ...`).
        self.assertNotIn("amount-note", html)
        self.assertNotIn("amount-sys", html)
        self.assertNotIn("el('p', 'cover-sub', v.statusMessage)", html)
        # Sender viewing their own 1:1 packet claimed by the friend must see `对方已领取`, never `你已领取该红包`.
        self.assertIn("对方已领取", html)
        self.assertIn("红包已被领完", html)
        self.assertIn("v.isSender", html)

    async def test_red_packet_stable_ticket_avatar_etag_304_and_413_json(self):
        mid = "rp_etag_ticket"
        _, rpid = await self._deliver_rp(mid, server="9599")
        self.daemon.red_packet_views[mid] = {
            "messageId": mid,
            "kind": "lucky_draw",
            "redPacketStatus": "unopened",
            "canOpen": True,
            "canViewDetails": False,
            "isSender": False,
            "senderName": "Alice",
            "senderUsername": "wxid_alice",
            "wishing": "恭喜发财",
            "detail": None,
        }
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "initData": owner_init},
        ) as r1:
            self.assertEqual(r1.status, 200)
            d1 = await r1.json()
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", json={"action": "inspect", "ticket": d1["ticket"]},
        ) as r2:
            self.assertEqual(r2.status, 200)
            d2 = await r2.json()
        self.assertEqual(d1["ticket"], d2["ticket"])

        av_url = f"{self.base}/red-packet/{rpid}/avatar/wxid_alice?ticket={d1['ticket']}"
        async with self.http.get(av_url) as r_av1:
            self.assertEqual(r_av1.status, 200)
            etag = r_av1.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        async with self.http.get(av_url, headers={"If-None-Match": etag}) as r_av2:
            self.assertEqual(r_av2.status, 304)
            self.assertEqual(r_av2.headers.get("ETag"), etag)

        big = json.dumps({"ticket": d1["ticket"], "pad": "x" * (70 * 1024)}).encode("utf-8")
        async with self.http.post(
            f"{self.base}/red-packet/{rpid}/data", data=big, headers={"Content-Type": "application/json"},
        ) as r_big:
            self.assertEqual(r_big.status, 413)


if __name__ == "__main__":
    unittest.main()
