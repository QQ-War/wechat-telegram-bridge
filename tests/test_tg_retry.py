"""Tests for Telegram delivery retry outbox (Issue #6)."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from telethon import errors

from bridge.botapi import BotApiClient, BotApiFileTooBigError
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from bridge.outbox import (
    compute_probe_backoff,
    compute_row_backoff,
    flood_wait_seconds,
    is_tg_writing_event,
    is_transient_tg_error,
    outbox_dedupe_spec,
)
from bridge.store import Store
from bridge.wechat import WeChatClient, WeChatError
from tests.fakes import BridgeTestMixin, FakeBot, FakeDaemon


class Task1ClassifierAndConfigTests(unittest.TestCase):
    def test_transient_tg_error_matrix(self) -> None:
        # Bot API httpx errors (untagged or _tg_origin=True)
        for exc in (
            httpx.ConnectError("refused"),
            httpx.ConnectTimeout("connect timed out"),
            httpx.ReadTimeout("read timed out"),
            httpx.WriteTimeout("write timed out"),
            httpx.PoolTimeout("pool timed out"),
            httpx.ReadError("reset"),
            httpx.RemoteProtocolError("disconnected"),
            httpx.ProxyError("proxy dead"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(is_transient_tg_error(exc))

        # MTProto / Telethon & transport errors
        for exc in (
            ConnectionResetError("reset"),
            TimeoutError("timeout"),
            asyncio.TimeoutError(),
            errors.FloodWaitError(request=None, capture=15),
            errors.ServerError(request=None, message="INTERNAL"),
            errors.TimedOutError(request=None, message="TIMEOUT"),
            errors.RPCError(request=None, message="Bad Gateway", code=502),
            errors.RPCError(request=None, message="Too Many Requests", code=429),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(is_transient_tg_error(exc))

        # Explicitly non-transient errors (must never poison queue or trip probe)
        wx_httpx = httpx.ConnectError("agent-wechat restarting")
        setattr(wx_httpx, "_tg_origin", False)
        for exc in (
            wx_httpx,
            WeChatError(503, "temporarily_unavailable", True),
            WeChatError(404, "not_found", False),
            BotApiFileTooBigError("too big"),
            errors.BadRequestError(request=None, message="Bad Request"),
            errors.ChatWriteForbiddenError(request=None),
            errors.ChatAdminRequiredError(request=None),
            errors.ChatIdInvalidError(request=None),
            errors.TopicDeletedError(request=None),
            errors.MessageNotModifiedError(request=None),
            errors.ChatNotModifiedError(request=None),
            FileNotFoundError("local file missing"),
            PermissionError("local disk denied"),
            ValueError("bad value"),
            asyncio.CancelledError(),
        ):
            with self.subTest(non_transient=type(exc).__name__):
                self.assertFalse(is_transient_tg_error(exc))

    def test_flood_wait_seconds(self) -> None:
        self.assertEqual(flood_wait_seconds(errors.FloodWaitError(request=None, capture=42)), 42.0)
        self.assertEqual(flood_wait_seconds(errors.FloodWaitError(request=None, capture=0)), 1.0)
        self.assertIsNone(flood_wait_seconds(httpx.ConnectError("x")))

    def test_backoff_bounds(self) -> None:
        # Global probe backoff: 2, 4, 8, 16, 30, 30 (+ jitter in [0, 0.5])
        with patch("bridge.outbox.random.uniform", return_value=0.0):
            self.assertEqual(compute_probe_backoff(1), 2.0)
            self.assertEqual(compute_probe_backoff(2), 4.0)
            self.assertEqual(compute_probe_backoff(3), 8.0)
            self.assertEqual(compute_probe_backoff(4), 16.0)
            self.assertEqual(compute_probe_backoff(5), 30.0)
            self.assertEqual(compute_probe_backoff(20), 30.0)
            # Per-row backoff: 2, 4, 8, ..., capped at 300s
            self.assertEqual(compute_row_backoff(0), 2.0)
            self.assertEqual(compute_row_backoff(1), 4.0)
            self.assertEqual(compute_row_backoff(8), 300.0)
            self.assertEqual(compute_row_backoff(50), 300.0)

    def test_is_tg_writing_event_and_dedupe_specs(self) -> None:
        for kind in (
            "message.committed",
            "message.updated",
            "message.recalled",
            "friend_request.updated",
            "moment_notice.committed",
            "moment_notice.removed",
            "contact.updated",
            "group.updated",
            "account.connection",
        ):
            self.assertTrue(is_tg_writing_event(kind), kind)
        for kind in ("moment_notice.read", "moment_feed.updated", "moment_feed.read", "thread.updated", "unknown"):
            self.assertFalse(is_tg_writing_event(kind), kind)

        self.assertEqual(
            outbox_dedupe_spec({"kind": "message.committed", "data": {"messageId": "m1"}}),
            ("msg:m1", False),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "message.updated", "data": {"messageId": "m1", "change": "file_upload_completed"}}),
            ("msg_file:m1", False),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "message.updated", "data": {"messageId": "m1", "change": "payment_status_changed"}}),
            ("msg_upd:m1", True),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "message.recalled", "data": {"threadId": "t1", "messageId": "m1"}}),
            ("recall:t1:m1", False),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "friend_request.updated", "data": {"requestId": "r9"}}),
            ("fr:r9", True),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "moment_notice.committed", "data": {"id": "n1"}}),
            ("mn_add:n1", False),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "moment_notice.removed", "data": {"momentId": "p1", "commentId": "c2"}}),
            ("mn_rem:p1:c2", False),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "contact.updated", "data": {"contactId": "wxid_a"}}),
            ("contact:wxid_a", True),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "group.updated", "data": {"groupId": "123@chatroom"}}),
            ("group:123@chatroom", True),
        )
        self.assertEqual(
            outbox_dedupe_spec({"kind": "account.connection", "data": {"state": "auth_required"}}),
            ("conn:auth_required", True),
        )

    def test_config_defaults_env_and_validation(self) -> None:
        cfg = BridgeConfig()
        self.assertEqual(cfg.tg_retry_max_age_hours, 72.0)
        self.assertEqual(cfg.tg_retry_max_items, 2000)

        with tempfile.TemporaryDirectory() as td:
            loaded = load_config(
                Path(td) / "config.toml",
                environ={
                    "TG_BOT_TOKEN": "123:tok",
                    "WECHAT_TOKEN": "wx-tok",
                    "TG_RETRY_MAX_AGE_HOURS": "48.5",
                    "TG_RETRY_MAX_ITEMS": "500",
                },
            )
            self.assertEqual(loaded.bridge.tg_retry_max_age_hours, 48.5)
            self.assertEqual(loaded.bridge.tg_retry_max_items, 500)

            # 0 items cleanly disables outbox
            disabled = load_config(
                Path(td) / "config.toml",
                environ={
                    "TG_BOT_TOKEN": "123:tok",
                    "WECHAT_TOKEN": "wx-tok",
                    "TG_RETRY_MAX_ITEMS": "0",
                },
            )
            self.assertEqual(disabled.bridge.tg_retry_max_items, 0)

        for bad in (
            {"tg_retry_max_age_hours": 0},
            {"tg_retry_max_age_hours": -5},
            {"tg_retry_max_age_hours": True},
            {"tg_retry_max_age_hours": float("inf")},
            {"tg_retry_max_items": -1},
            {"tg_retry_max_items": True},
            {"tg_retry_max_items": "abc"},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    BridgeConfig(**bad)


class Task1OriginTaggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_botapi_tags_tg_origin_true_and_wechat_tags_false(self) -> None:
        def bot_handler(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("tg blocked")

        bot = BotApiClient("123:tok")
        bot._http = httpx.AsyncClient(transport=httpx.MockTransport(bot_handler))
        try:
            with patch("bridge.botapi.asyncio.sleep", return_value=None):
                with self.assertRaises(httpx.ConnectError) as cm_bot:
                    await bot._api("sendMessage", json_body={"chat_id": 1, "text": "hi"})
            self.assertIs(getattr(cm_bot.exception, "_tg_origin", None), True)
            self.assertTrue(is_transient_tg_error(cm_bot.exception))
        finally:
            await bot.disconnect()

        def wx_handler(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("wx daemon restarting")

        wx = WeChatClient("http://127.0.0.1:6174", "tok", "acc1")
        wx._read_retry_delays = ()
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(transport=httpx.MockTransport(wx_handler))
        try:
            with self.assertRaises(httpx.ConnectError) as cm_wx:
                await wx.message("m1")
            self.assertIs(getattr(cm_wx.exception, "_tg_origin", None), False)
            self.assertFalse(is_transient_tg_error(cm_wx.exception))
        finally:
            await wx.close()


class Task2StoreOutboxTests(unittest.TestCase):
    def test_enqueue_dedupe_head_of_line_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "bridge.db"
            st = Store(db_path)
            try:
                # Session A: two messages in FIFO order; duplicate dedupe_key ignored
                id1, drop1 = st.enqueue_outbox(
                    "wxid_a", "message.committed", {"kind": "message.committed", "data": {"messageId": "m1"}},
                    dedupe_key="msg:m1", created_at=100.0, next_retry_at=100.0,
                )
                id1_dup, _ = st.enqueue_outbox(
                    "wxid_a", "message.committed", {"kind": "message.committed", "data": {"messageId": "m1", "x": 2}},
                    dedupe_key="msg:m1", replace_on_dedupe=False, created_at=101.0, next_retry_at=101.0,
                )
                self.assertEqual(id1, id1_dup)
                self.assertEqual(drop1, 0)

                id2, _ = st.enqueue_outbox(
                    "wxid_a", "message.committed", {"kind": "message.committed", "data": {"messageId": "m2"}},
                    dedupe_key="msg:m2", created_at=102.0, next_retry_at=102.0,
                )
                # Session B: replace_on_dedupe updates payload in place while preserving original id
                id_b1, _ = st.enqueue_outbox(
                    "wxid_b", "contact.updated", {"kind": "contact.updated", "data": {"contactId": "wxid_b", "v": 1}},
                    dedupe_key="contact:wxid_b", replace_on_dedupe=True, created_at=103.0, next_retry_at=103.0,
                )
                id_b2, _ = st.enqueue_outbox(
                    "wxid_b", "contact.updated", {"kind": "contact.updated", "data": {"contactId": "wxid_b", "v": 2}},
                    dedupe_key="contact:wxid_b", replace_on_dedupe=True, created_at=104.0, next_retry_at=104.0,
                )
                self.assertEqual(id_b1, id_b2)
                self.assertEqual(st.outbox_sessions(), {"wxid_a", "wxid_b"})
                self.assertTrue(st.outbox_has_session("wxid_a"))

                # Head-of-line: only id1 for wxid_a and id_b1 for wxid_b are returned
                heads = st.outbox_due_heads(now=105.0)
                self.assertEqual([h["id"] for h in heads], [id1, id_b1])
                self.assertEqual(heads[1]["payload"]["data"]["v"], 2)

                # Rescheduling id1 into the future MUST block id2 in the same session, but NOT wxid_b
                st.outbox_reschedule(id1, next_retry_at=200.0, last_error="FloodWait 95s")
                heads_after = st.outbox_due_heads(now=150.0)
                self.assertEqual([h["id"] for h in heads_after], [id_b1])
                self.assertEqual(st.outbox_next_retry_at(), 103.0)

                st.outbox_complete(id_b1)
                self.assertFalse(st.outbox_has_session("wxid_b"))
                self.assertEqual(st.outbox_next_retry_at(), 200.0)
            finally:
                st.close()

            # Reopen SQLite (simulated process restart): pending rows & attempts survive
            st2 = Store(db_path)
            try:
                self.assertEqual(st2.outbox_sessions(), {"wxid_a"})
                heads2 = st2.outbox_due_heads(now=200.0)
                self.assertEqual(len(heads2), 1)
                self.assertEqual(heads2[0]["id"], id1)
                self.assertEqual(heads2[0]["attempts"], 1)
                self.assertIn("FloodWait", heads2[0]["last_error"])

                # Completing id1 unlocks id2
                st2.outbox_complete(id1)
                heads3 = st2.outbox_due_heads(now=200.0)
                self.assertEqual([h["id"] for h in heads3], [id2])
                st2.outbox_complete(id2)
                self.assertEqual(st2.outbox_sessions(), set())
                self.assertIsNone(st2.outbox_next_retry_at())
            finally:
                st2.close()

    def test_prune_ttl_overflow_and_persistent_drop_stats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "bridge.db"
            st = Store(db_path)
            try:
                # Enqueue 4 items with max_items=3 -> oldest 1 evicted immediately
                ids = []
                for i in range(4):
                    rid, dropped = st.enqueue_outbox(
                        f"s{i}", "message.committed", {"kind": "message.committed", "data": {"messageId": f"m{i}"}},
                        dedupe_key=f"msg:m{i}", created_at=1000.0 + i * 10.0, next_retry_at=1000.0, max_items=3,
                    )
                    ids.append((rid, dropped))
                self.assertEqual([d for _, d in ids], [0, 0, 0, 1])
                self.assertEqual(st.outbox_sessions(), {"s1", "s2", "s3"})

                # Now prune by TTL: at now=2000, max_age=985 -> s1 (1010 < 1015) expires, s2 (1020) and s3 (1030) stay
                exp, ovf = st.prune_outbox(now=2000.0, max_age_seconds=985.0, max_items=3)
                self.assertEqual((exp, ovf), (1, 0))
                self.assertEqual(st.outbox_sessions(), {"s2", "s3"})

                # Prune by smaller max_items=1 -> s2 evicted
                exp2, ovf2 = st.prune_outbox(now=2000.0, max_age_seconds=985.0, max_items=1)
                self.assertEqual((exp2, ovf2), (0, 1))
                self.assertEqual(st.outbox_sessions(), {"s3"})
            finally:
                st.close()

            # Drop stats persist across reopen until explicitly cleared
            st2 = Store(db_path)
            try:
                stats = st2.get_outbox_drop_stats()
                self.assertIsNotNone(stats)
                self.assertEqual(stats["expired"], 1)
                self.assertEqual(stats["overflow"], 2)
                st2.clear_outbox_drop_stats()
                self.assertIsNone(st2.get_outbox_drop_stats())
            finally:
                st2.close()


class Task3OutboxOrchestrationTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = 999
        self.b._outbox_probe_base = 0.01
        self.b._outbox_probe_cap = 0.05
        self.b._outbox_row_base = 0.01
        self.b._outbox_row_cap = 0.05
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.b.store.link("wxid_bob", -1002, "Bob")
        self.daemon.threads["wxid_alice"] = {"id": "wxid_alice", "kind": "direct", "displayName": "Alice"}
        self.daemon.threads["wxid_bob"] = {"id": "wxid_bob", "kind": "direct", "displayName": "Bob"}

    def _add_text(self, mid: str, tid: str, body: str, *, direction: str = "incoming") -> None:
        self.daemon.messages[mid] = {
            "id": mid,
            "threadId": tid,
            "serverId": mid.lstrip("m") or "1",
            "type": 1,
            "body": body,
            "direction": direction,
            "createdAt": "2026-12-22T12:00:00Z",
        }

    async def test_issue6_outage_persists_and_replays_in_order_without_duplicates(self) -> None:
        self._add_text("m1", "wxid_alice", "first during outage")
        self._add_text("m2", "wxid_alice", "second during outage")
        self._add_text("m3", "wxid_alice", "third right after probe")

        tg_down = True
        orig_send = self.b.bot.send_message

        async def flaky_send(chat, text, **kw):
            if tg_down:
                raise httpx.ConnectError("api.telegram.org unreachable")
            return await orig_send(chat, text, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("api.telegram.org unreachable")
            return self.b.bot_me

        self.b.bot.send_message = flaky_send
        self.b.bot.get_me = flaky_get_me

        # While Telegram is unreachable, m1 fails & enters outage; m2 queues directly in order
        await self.event("m1", "wxid_alice")
        await self.event("m2", "wxid_alice")
        self.assertEqual(self.b.bot.sent, [])
        self.assertEqual(self.b.store.outbox_count(), 2)
        self.assertGreater(self.b._tg_outage_streak, 0)

        # Telegram comes back; m3 arrives before worker drains m1/m2 -> MUST NOT overtake m1/m2!
        tg_down = False
        await self.event("m3", "wxid_alice")
        self.assertEqual(self.b.bot.sent, [])
        self.assertEqual(self.b.store.outbox_count(), 3)

        # Drain outbox until empty
        for _ in range(10):
            if self.b.store.outbox_count() == 0:
                break
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)

        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(self.b._tg_outage_streak, 0)
        texts = [m.text for m in self.b.bot.sent]
        self.assertEqual(texts, ["first during outage", "second during outage", "third right after probe"])

    async def test_single_item_read_timeout_does_not_starve_other_sessions(self) -> None:
        self._add_text("m1", "wxid_alice", "always-timeout-item")
        self._add_text("m2", "wxid_bob", "healthy-bob-msg")

        orig_send = self.b.bot.send_message
        alice_attempts = 0

        async def selective_send(chat, text, **kw):
            nonlocal alice_attempts
            if chat == -1001:
                alice_attempts += 1
                raise httpx.ReadTimeout("slow upload timed out")
            return await orig_send(chat, text, **kw)

        async def healthy_get_me():
            return self.b.bot_me

        self.b.bot.send_message = selective_send
        self.b.bot.get_me = healthy_get_me

        # Initial failure enters outbox, then bob also queues while streak > 0
        await self.event("m1", "wxid_alice")
        await self.event("m2", "wxid_bob")
        self.assertEqual(self.b.store.outbox_count(), 2)

        # Probe succeeds -> drain runs: alice fails ReadTimeout, re-probe succeeds -> alice gets per-row backoff,
        # global streak stays 0, and bob drains in the VERY SAME pass!
        await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)
        self.assertEqual(self.b._tg_outage_streak, 0)
        self.assertEqual([m.text for m in self.b.bot.sent], ["healthy-bob-msg"])
        self.assertEqual(self.b.store.outbox_count(), 1)
        self.assertGreaterEqual(alice_attempts, 2)

    async def test_flood_wait_defers_only_affected_session(self) -> None:
        self._add_text("m1", "wxid_alice", "alice-flooded")
        self._add_text("m2", "wxid_bob", "bob-immediate")

        orig_send = self.b.bot.send_message

        async def flood_alice(chat, text, **kw):
            if chat == -1001:
                raise errors.FloodWaitError(request=None, capture=30)
            return await orig_send(chat, text, **kw)

        self.b.bot.send_message = flood_alice
        await self.event("m1", "wxid_alice")
        # FloodWait must NOT trigger global outage
        self.assertEqual(self.b._tg_outage_streak, 0)
        self.assertEqual(self.b.store.outbox_count(), 1)

        # Bob sends immediately without waiting for Alice's FloodWait
        await self.event("m2", "wxid_bob")
        self.assertEqual([m.text for m in self.b.bot.sent], ["bob-immediate"])

    async def test_drop_summary_sent_once_after_recovery(self) -> None:
        self.b._outbox_max_items = 2
        self._add_text("m1", "wxid_alice", "msg-1")
        self._add_text("m2", "wxid_alice", "msg-2")
        self._add_text("m3", "wxid_alice", "msg-3")

        tg_down = True
        orig_send = self.b.bot.send_message

        async def flaky_send(chat, text, **kw):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_send(chat, text, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b.bot.send_message = flaky_send
        self.b.bot.get_me = flaky_get_me

        await self.event("m1", "wxid_alice")
        await self.event("m2", "wxid_alice")
        await self.event("m3", "wxid_alice")  # overflows m1 -> 1 dropped
        self.assertEqual(self.b.store.outbox_count(), 2)
        self.assertEqual(self.b.store.get_outbox_drop_stats()["overflow"], 1)

        tg_down = False
        for _ in range(6):
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)
            if self.b.store.outbox_count() == 0 and self.b.store.get_outbox_drop_stats() is None:
                break

        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertIsNone(self.b.store.get_outbox_drop_stats())
        alice_texts = [m.text for m in self.b.bot.sent if m.chat == -1001]
        owner_texts = [m.text for m in self.b.bot.sent if m.chat == 999]
        self.assertEqual(alice_texts, ["msg-2", "msg-3"])
        self.assertEqual(len(owner_texts), 1)
        self.assertIn("1 条", owner_texts[0])

    async def test_non_transient_error_is_not_queued_and_does_not_block_session(self) -> None:
        self._add_text("m1", "wxid_alice", "bad-html")
        self._add_text("m2", "wxid_alice", "good-next")

        orig_send = self.b.bot.send_message

        async def bad_first(chat, text, **kw):
            if text == "bad-html":
                raise errors.BadRequestError(request=None, message="ENTITY_BOUNDS_INVALID")
            return await orig_send(chat, text, **kw)

        self.b.bot.send_message = bad_first
        await self.event("m1", "wxid_alice")
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(self.b._tg_outage_streak, 0)

        await self.event("m2", "wxid_alice")
        self.assertEqual([m.text for m in self.b.bot.sent], ["good-next"])

    async def test_deferred_outgoing_enqueues_on_transient_error(self) -> None:
        self._add_text("m_out", "wxid_alice", "from phone", direction="outgoing")
        tg_down = True
        orig_send = self.b.bot.send_message

        async def flaky_send(chat, text, **kw):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_send(chat, text, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b.bot.send_message = flaky_send
        self.b.bot.get_me = flaky_get_me

        await self.b._deferred_outgoing(self.daemon.messages["m_out"], "live")
        self.assertEqual(self.b.store.outbox_count(), 1)

        tg_down = False
        await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("from phone", self.b.bot.sent[0].text)


if __name__ == "__main__":
    unittest.main()
