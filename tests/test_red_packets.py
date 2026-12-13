"""WeChat Pay ordinary red packet inspection and opening (agent-wechat >= 4.7.0)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

import httpx

from bridge.store import Store
from bridge.wechat import (
    WeChatClient,
    WeChatError,
    is_ordinary_red_packet,
    is_red_packet_message,
)
from tests.fakes import ACC, FakeDaemon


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


if __name__ == "__main__":
    unittest.main()
