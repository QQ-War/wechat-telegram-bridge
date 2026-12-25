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
from tests.fakes import BridgeTestMixin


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
        wx_httpx._tg_origin = False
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

    def test_config_defaults_toml_and_validation(self) -> None:
        cfg = BridgeConfig()
        self.assertEqual(cfg.tg_retry_max_age_hours, 72.0)
        self.assertEqual(cfg.tg_retry_max_items, 2000)

        base_env = {
            "TG_BOT_TOKEN": "123:tok",
            "WECHAT_TOKEN": "wx-tok",
        }
        with tempfile.TemporaryDirectory() as td:
            # Removed retry env vars are ignored; defaults apply without config.toml
            ignored = load_config(
                Path(td) / "missing.toml",
                environ={
                    **base_env,
                    "TG_RETRY_MAX_AGE_HOURS": "48.5",
                    "TG_RETRY_MAX_ITEMS": "500",
                },
            )
            self.assertEqual(ignored.bridge.tg_retry_max_age_hours, 72.0)
            self.assertEqual(ignored.bridge.tg_retry_max_items, 2000)

            toml_path = Path(td) / "config.toml"
            toml_path.write_text(
                "[bridge]\ntg_retry_max_age_hours = 48.5\ntg_retry_max_items = 500\n",
                encoding="utf-8",
            )
            loaded = load_config(toml_path, environ=base_env)
            self.assertEqual(loaded.bridge.tg_retry_max_age_hours, 48.5)
            self.assertEqual(loaded.bridge.tg_retry_max_items, 500)

            # 0 items cleanly disables outbox
            toml_path.write_text("[bridge]\ntg_retry_max_items = 0\n", encoding="utf-8")
            disabled = load_config(toml_path, environ=base_env)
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


class Task4MediaGroupOutboxTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = 999
        self.b._outbox_probe_base = 0.01
        self.b._outbox_probe_cap = 0.05
        self.b._wx_group_idle = 0.02
        self.b._wx_group_max_wait = 0.05
        self.b.bot.album_returns_list = True
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.daemon.threads["wxid_alice"] = {"id": "wxid_alice", "kind": "direct", "displayName": "Alice"}

    def _add_grouped_image(self, mid: str, server_id: str, mg_id: str, count: int) -> None:
        self.daemon.messages[mid] = {
            "id": mid,
            "threadId": "wxid_alice",
            "serverId": server_id,
            "type": 3,
            "body": "",
            "direction": "incoming",
            "createdAt": "2026-12-22T12:00:00Z",
            "mediaGroup": {"id": mg_id, "count": count, "type": "image"},
        }

    async def test_media_group_flush_failure_requeues_and_replays_as_album(self) -> None:
        self._add_grouped_image("mg1", "101", "grp-a", 2)
        self._add_grouped_image("mg2", "102", "grp-a", 2)

        tg_down = True
        orig_send_file = self.b.bot.send_file

        async def flaky_send_file(chat, file, **kw):
            if tg_down:
                raise httpx.ConnectError("tg down during album flush")
            return await orig_send_file(chat, file, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("tg down")
            return self.b.bot_me

        self.b.bot.send_file = flaky_send_file
        self.b.bot.get_me = flaky_get_me

        await self.event("mg1", "wxid_alice")
        await self.event("mg2", "wxid_alice")
        await self.b._flush_wx_media_groups_for_thread("wxid_alice")

        # Both members must be persisted into tg_outbox after failed flush (not lost!)
        self.assertEqual(self.b.store.outbox_count(), 2)
        self.assertEqual(self.b.bot.sent, [])

        # Recover and replay outbox -> delivered without duplicates
        tg_down = False
        for _ in range(6):
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)
            if self.b.store.outbox_count() == 0:
                break
        await self.b._flush_wx_media_groups_for_thread("wxid_alice")

        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertTrue(self.b.store.seen_wx_msg("mg1"))
        self.assertTrue(self.b.store.seen_wx_msg("mg2"))
        self.assertEqual(len(self.b.bot.sent), 2)

    async def test_media_group_partial_chunk_failure_requeues_only_unsent_chunk(self) -> None:
        # 12 photos -> Telegram splits into chunk 0 (10 items) and chunk 1 (2 items)
        for i in range(1, 13):
            self._add_grouped_image(f"big{i}", str(200 + i), "grp-big", 12)

        orig_send_file = self.b.bot.send_file
        album_calls = 0

        async def fail_second_chunk(chat, file, **kw):
            nonlocal album_calls
            album_calls += 1
            if album_calls == 2:
                raise httpx.ConnectError("proxy died on chunk 2")
            return await orig_send_file(chat, file, **kw)

        async def healthy_get_me():
            return self.b.bot_me

        self.b.bot.send_file = fail_second_chunk
        self.b.bot.get_me = healthy_get_me

        for i in range(1, 13):
            await self.event(f"big{i}", "wxid_alice")
        # Wait for the triggered flush task to settle
        await asyncio.sleep(0.05)
        await self.b._flush_wx_media_groups_for_thread("wxid_alice")

        # Chunk 0 (10 items) succeeded and is mapped; ONLY the 2 unsent items from chunk 1 are in outbox
        self.assertEqual(len(self.b.bot.sent), 10)
        self.assertEqual(self.b.store.outbox_count(), 2)

        # Replay outbox -> only the 2 remaining items are sent (total 12, zero duplicates!)
        for _ in range(6):
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)
            if self.b.store.outbox_count() == 0:
                break
        await self.b._flush_wx_media_groups_for_thread("wxid_alice")

        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 12)
        for i in range(1, 13):
            self.assertTrue(self.b.store.seen_wx_msg(f"big{i}"))

    async def test_media_group_502_does_not_fallback_to_individual_sends(self) -> None:
        self._add_grouped_image("mg502_1", "301", "grp-502", 2)
        self._add_grouped_image("mg502_2", "302", "grp-502", 2)

        send_file_calls = 0

        async def rpc_502(chat, file, **kw):
            nonlocal send_file_calls
            send_file_calls += 1
            raise errors.RPCError(request=None, message="Bad Gateway", code=502)

        self.b.bot.send_file = rpc_502
        await self.event("mg502_1", "wxid_alice")
        await self.event("mg502_2", "wxid_alice")
        await asyncio.sleep(0.05)
        await self.b._flush_wx_media_groups_for_thread("wxid_alice")

        # Must NOT have fallen back to individual sends (only 1 album call, then requeued)
        self.assertEqual(send_file_calls, 1)
        self.assertEqual(self.b.store.outbox_count(), 2)

    async def test_close_persists_buffered_media_group_to_outbox(self) -> None:
        self.b._wx_group_idle = 60.0
        self.b._wx_group_max_wait = 60.0
        self._add_grouped_image("shut1", "401", "grp-shut", 3)
        self._add_grouped_image("shut2", "402", "grp-shut", 3)

        await self.event("shut1", "wxid_alice")
        await self.event("shut2", "wxid_alice")
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b._wx_media_groups), 1)

        db_path = self.b.cfg.data_dir / "bridge.db"
        await self.b.close()

        reopened = Store(db_path)
        try:
            self.assertEqual(reopened.outbox_count(), 2)
        finally:
            reopened.close()


class Task5AllEventsOutboxTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.wx_state = "online"
        self.b._outbox_probe_base = 0.01
        self.b._outbox_probe_cap = 0.05
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.b.store.link("100@chatroom", -2001, "👥 Dev")
        self.daemon.threads["wxid_alice"] = {"id": "wxid_alice", "kind": "direct", "displayName": "Alice"}
        self.daemon.threads["100@chatroom"] = {"id": "100@chatroom", "kind": "group", "displayName": "Dev"}

    async def _drain_all(self) -> None:
        for _ in range(12):
            if self.b.store.outbox_count() == 0:
                break
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)

    async def test_message_committed_then_recalled_replays_in_order(self) -> None:
        self.daemon.messages["m_rec"] = {
            "id": "m_rec",
            "threadId": "wxid_alice",
            "serverId": "501",
            "type": 1,
            "body": "oops typo",
            "direction": "incoming",
            "createdAt": "2026-12-22T12:00:00Z",
        }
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

        await self.event("m_rec", "wxid_alice")
        await self.b.handle_event({
            "cursor": "2",
            "kind": "message.recalled",
            "data": {"threadId": "wxid_alice", "messageId": "m_rec", "serverId": "501"},
        })
        self.assertEqual(self.b.store.outbox_count(), 2)

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 2)
        self.assertEqual(self.b.bot.sent[0].text, "oops typo")
        self.assertIn("撤回", self.b.bot.sent[1].text)
        self.assertEqual(self.b.bot.sent[1].kwargs.get("reply_to"), self.b.bot.sent[0].id)

    async def test_recall_alone_and_removed_delete_retry_on_outage(self) -> None:
        # Pre-existing mapped message
        self.b.store.map_message(-1001, "bot", 77, "wxid_alice", "m_pat", "601")
        tg_down = True
        orig_del = self.b.bot.delete_messages

        async def flaky_del(chat, ids):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_del(chat, ids)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b.bot.delete_messages = flaky_del
        self.b.bot.get_me = flaky_get_me

        await self.b.handle_event({
            "cursor": "3",
            "kind": "message.recalled",
            "data": {"threadId": "wxid_alice", "messageId": "m_pat", "serverId": "601", "removed": True},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        # Mapping must NOT be deleted until delete_messages succeeds
        self.assertIsNotNone(self.b.store.tg_msgs_for_wx("wxid_alice", "m_pat", "601", tg_chat=-1001))

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertIn(77, self.b.bot.deleted)
        self.assertIsNone(self.b.store.tg_msgs_for_wx("wxid_alice", "m_pat", "601", tg_chat=-1001))

    async def test_message_updated_text_edit_retries_on_outage(self) -> None:
        self.daemon.messages["m_upd"] = {
            "id": "m_upd",
            "threadId": "wxid_alice",
            "serverId": "701",
            "type": 1,
            "body": "v1",
            "direction": "incoming",
            "createdAt": "2026-12-22T12:00:00Z",
        }
        await self.event("m_upd", "wxid_alice")
        self.assertEqual(len(self.b.bot.sent), 1)

        self.daemon.messages["m_upd"]["body"] = "v2 updated"
        tg_down = True
        orig_edit = self.b.bot.edit_message

        async def flaky_edit(chat, msg_id, text=None, **kw):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_edit(chat, msg_id, text, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b.bot.edit_message = flaky_edit
        self.b.bot.get_me = flaky_get_me

        await self.b.handle_event({
            "cursor": "4",
            "kind": "message.updated",
            "data": {"threadId": "wxid_alice", "messageId": "m_upd"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        self.assertEqual(self.b.bot.edited, [])

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.edited), 1)
        self.assertIn("v2 updated", self.b.bot.edited[0][2])

    async def test_friend_request_updated_retries_and_does_not_mark_seen_early(self) -> None:
        self.daemon.requests["req-1"] = {
            "id": "req-1",
            "direction": "incoming",
            "actionable": True,
            "state": "pending",
            "version": "v1",
            "displayName": "Charlie",
            "message": "hi add me",
        }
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

        await self.b.handle_event({
            "cursor": "5",
            "kind": "friend_request.updated",
            "data": {"requestId": "req-1"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        self.assertIsNone(self.b.store.get("friend_request:req-1"))

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(self.b.store.get("friend_request:req-1"), "v1")
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("Charlie", self.b.bot.sent[0].text)

    async def test_moment_notice_committed_and_removed_preserve_db_state_and_retry(self) -> None:
        async def fake_moment(mid, *, refresh=False):
            return {"id": mid, "text": "hello world"}

        self.b.wx.moment = fake_moment
        tg_down = True
        orig_send = self.b.bot.send_message
        orig_edit = self.b.bot.edit_message

        async def flaky_send(chat, text, **kw):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_send(chat, text, **kw)

        async def flaky_edit(chat, msg_id, text=None, **kw):
            if tg_down:
                raise httpx.ConnectError("down")
            return await orig_edit(chat, msg_id, text, **kw)

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b.bot.send_message = flaky_send
        self.b.bot.edit_message = flaky_edit
        self.b.bot.get_me = flaky_get_me

        # Both committed and removed arrive while Telegram is unreachable
        await self.b.handle_event({
            "cursor": "6",
            "kind": "moment_notice.committed",
            "data": {
                "id": "mn-1",
                "momentId": "post-1",
                "commentId": "c-1",
                "kind": "comment",
                "from": "wxid_alice",
                "fromName": "Alice",
                "text": "nice pic!",
                "unread": True,
            },
        })
        await self.b.handle_event({
            "cursor": "7",
            "kind": "moment_notice.removed",
            "data": {"id": "mn-1", "momentId": "post-1", "commentId": "c-1"},
        })
        self.assertEqual(self.b.store.outbox_count(), 2)
        self.assertIsNone(self.b.store.get_moment_notice("mn-1"))

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertEqual(len(self.b.bot.edited), 1)
        self.assertIn("已被删除", self.b.bot.edited[0][2])
        rec = self.b.store.get_moment_notice("mn-1")
        self.assertIsNotNone(rec)
        self.assertTrue(rec["removed"])

        # Now test moment_notice.removed failing standalone on an already-delivered notice
        self.b.store.save_moment_notice("mn-2", "post-2", "c-2", 999, 88, "💬 Alice 评论了你")
        tg_down = True
        await self.b.handle_event({
            "cursor": "8",
            "kind": "moment_notice.removed",
            "data": {"id": "mn-2", "momentId": "post-2", "commentId": "c-2"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        # MUST NOT be marked removed in DB before edit_message succeeds!
        self.assertFalse(self.b.store.get_moment_notice("mn-2")["removed"])

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertTrue(self.b.store.get_moment_notice("mn-2")["removed"])

    async def test_contact_updated_retries_title_sync_and_coalesces(self) -> None:
        self.daemon.threads["wxid_alice"]["displayName"] = "Alice New"
        tg_down = True
        orig_user_call = type(self.b.user).__call__

        async def flaky_user_call(user_self, req):
            if tg_down:
                raise ConnectionResetError("mtproto down")
            return await orig_user_call(user_self, req)

        async def flaky_get_me():
            if tg_down:
                raise ConnectionResetError("mtproto down")
            return self.b.bot_me

        self.b.bot.get_me = flaky_get_me
        with patch.object(type(self.b.user), "__call__", flaky_user_call):
            await self.b.handle_event({"cursor": "9", "kind": "contact.updated", "data": {"contactId": "wxid_alice"}})
            self.daemon.threads["wxid_alice"]["displayName"] = "Alice Final"
            await self.b.handle_event({"cursor": "10", "kind": "contact.updated", "data": {"contactId": "wxid_alice"}})
            # Coalesced into 1 pending outbox entry
            self.assertEqual(self.b.store.outbox_count(), 1)

            tg_down = False
            await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(self.b._link_title("wxid_alice"), "Alice Final")

    async def test_group_updated_defers_snapshot_so_cumulative_diff_is_preserved(self) -> None:
        # Seed baseline snapshot: Alice was in the group
        self.b._save_group_snapshot(
            "100@chatroom", name="Dev", members={"wxid_alice": "Alice"}, in_group=True,
        )
        self.daemon.threads["100@chatroom"] = {
            "id": "100@chatroom",
            "kind": "group",
            "name": "Dev",
            "displayName": "Dev",
            "isInGroup": True,
            "memberCount": 2,
        }
        self.daemon.group_members["100@chatroom"] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob"},
        ]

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

        # Event 1: Bob joined during outage
        await self.b.handle_event({
            "cursor": "11",
            "kind": "group.updated",
            "data": {"groupId": "100@chatroom", "membersRefreshed": True},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        # Snapshot MUST still reflect only Alice so Bob's join is not lost!
        self.assertEqual(set(self.b._load_group_snapshot("100@chatroom")["members"]), {"wxid_alice"})

        # Event 2: Charlie also joined while still offline -> coalesces into 1 outbox row
        self.daemon.threads["100@chatroom"]["memberCount"] = 3
        self.daemon.group_members["100@chatroom"].append({"id": "wxid_charlie", "displayName": "Charlie"})
        await self.b.handle_event({
            "cursor": "12",
            "kind": "group.updated",
            "data": {"groupId": "100@chatroom", "membersRefreshed": True},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)

        # Recover -> 1 cumulative notice mentioning BOTH Bob and Charlie, and snapshot updated!
        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("Bob", self.b.bot.sent[0].text)
        self.assertIn("Charlie", self.b.bot.sent[0].text)
        self.assertEqual(
            set(self.b._load_group_snapshot("100@chatroom")["members"]),
            {"wxid_alice", "wxid_bob", "wxid_charlie"},
        )

    async def test_account_connection_signed_out_retries_and_skips_if_recovered_online(self) -> None:
        # Case A: WeChat signs out while Telegram is down, and is STILL signed out when Telegram recovers
        acc_state = {"authenticated": False, "connection": "offline"}

        async def fake_account_info():
            return dict(acc_state)

        self.b.wx.account_info = fake_account_info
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

        await self.b.handle_event({
            "cursor": "13",
            "kind": "account.connection",
            "data": {"state": "auth_required"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)
        self.assertEqual(self.b.bot.sent, [])

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("退出登录", self.b.bot.sent[0].text)

        # Case B: WeChat signs out while Telegram is down, then recovers online BEFORE Telegram comes back
        self.b._mark_wx_online()
        self.b.bot.sent.clear()
        tg_down = True
        await self.b.handle_event({
            "cursor": "14",
            "kind": "account.connection",
            "data": {"state": "auth_required"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)

        # WeChat is back online by the time Telegram recovers -> stale signed-out alert MUST be skipped!
        acc_state["authenticated"] = True
        acc_state["connection"] = "online"
        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(self.b.bot.sent, [])


class Task6ReviewFixesTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.wx_state = "online"
        self.b._outbox_probe_base = 0.01
        self.b._outbox_probe_cap = 0.05
        self.b._outbox_row_base = 0.01
        self.b._outbox_row_cap = 0.05
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.b.store.link("wxid_bob", -1002, "Bob")
        self.b.store.link("100@chatroom", -2001, "👥 Dev")
        self.daemon.threads["wxid_alice"] = {"id": "wxid_alice", "kind": "direct", "displayName": "Alice"}
        self.daemon.threads["wxid_bob"] = {"id": "wxid_bob", "kind": "direct", "displayName": "Bob"}

    async def _drain_all(self) -> None:
        for _ in range(12):
            if self.b.store.outbox_count() == 0:
                break
            await self.b._outbox_step(now=max(time.time(), self.b._tg_next_probe_at) + 1.0)

    async def test_finding1_mtproto_reconnecting_fails_fast_without_hanging_or_leaking_get_me(self) -> None:
        from telethon import TelegramClient

        class _FakeMTProto(TelegramClient):
            def __init__(self, *, live: bool):
                # Bypass real TelegramClient.__init__
                self._sender = SimpleNamespace(
                    _user_connected=True,
                    _reconnecting=not live,
                    _reconnect_task=None,
                    _connection=SimpleNamespace(_connected=live),
                )
                self.get_me_calls = 0
                self.send_calls = 0

            def is_connected(self):
                return True  # Mimics Telethon 1.45 keeping _user_connected=True during _reconnect()!

            async def get_me(self):
                self.get_me_calls += 1
                return SimpleNamespace(username="mybot")

            async def send_message(self, *a, **kw):
                self.send_calls += 1
                raise AssertionError("must fail fast before calling hanging MTProtoSender.send()")

        mt_bot = _FakeMTProto(live=False)
        self.b.bot = mt_bot
        self.daemon.messages["m_mt"] = {
            "id": "m_mt", "threadId": "wxid_alice", "serverId": "901", "type": 1,
            "body": "mtproto msg", "direction": "incoming", "createdAt": "2026-12-22T12:00:00Z",
        }

        # Live event must fail-fast into outbox without invoking send_message
        await self.event("m_mt", "wxid_alice")
        self.assertEqual(mt_bot.send_calls, 0)
        self.assertEqual(self.b.store.outbox_count(), 1)

        # Probe must return False without leaking get_me() into _send_queue
        self.assertFalse(await self.b._probe_telegram_reachable())
        self.assertEqual(mt_bot.get_me_calls, 0)

        # When bot is live but user (bot_only=False) is reconnecting, probe still returns False!
        mt_bot._sender._reconnecting = False
        mt_bot._sender._connection._connected = True
        mt_user = _FakeMTProto(live=False)
        self.b.user = mt_user
        self.b.bot_only = False
        self.assertFalse(await self.b._probe_telegram_reachable())
        self.assertEqual(mt_bot.get_me_calls, 0)

        # Once both are live, probe succeeds
        mt_user._sender._reconnecting = False
        mt_user._sender._connection._connected = True
        self.assertTrue(await self.b._probe_telegram_reachable())
        self.assertEqual(mt_bot.get_me_calls, 1)

    def test_finding2_telegram_client_sets_raise_last_call_error_and_infinite_reconnect(self) -> None:
        calls: list[dict] = []

        class _CaptureTC:
            def __init__(self, *args, **kwargs):
                calls.append(kwargs)
                self.session = None

        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=123, api_hash="abc", bot_token="1:tok"),
                BridgeConfig(mode="groups"),
                Path(td) / "config.toml",
            )
            with patch("bridge.core.TelegramClient", _CaptureTC):
                br = Bridge(cfg)
                br.store.close()
        self.assertEqual(len(calls), 2)
        for kw in calls:
            self.assertIsNone(kw.get("connection_retries"))
            self.assertEqual(kw.get("retry_delay"), 5)
            self.assertIs(kw.get("auto_reconnect"), True)
            self.assertIs(kw.get("raise_last_call_error"), True)

    async def test_finding3_ensure_topic_propagates_transient_error_to_outbox(self) -> None:
        self.b.topics = True
        self.b.bot_only = True
        self.b.forum_chat = -1009000000001
        self.daemon.threads["wxid_new"] = {"id": "wxid_new", "kind": "direct", "displayName": "Brand New"}
        self.daemon.messages["m_new"] = {
            "id": "m_new", "threadId": "wxid_new", "serverId": "902", "type": 1,
            "body": "first msg from new contact", "direction": "incoming", "createdAt": "2026-12-22T12:00:00Z",
        }

        tg_down = True
        created = []

        async def flaky_create_topic(forum, title, **kw):
            if tg_down:
                raise httpx.ConnectError("down during createForumTopic")
            created.append((forum, title))
            return 555

        async def flaky_get_me():
            if tg_down:
                raise httpx.ConnectError("down")
            return self.b.bot_me

        self.b._create_topic = flaky_create_topic
        self.b.bot.get_me = flaky_get_me

        await self.event("m_new", "wxid_new")
        self.assertEqual(self.b.store.outbox_count(), 1)
        self.assertEqual(created, [])

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(created, [(-1009000000001, "Brand New")])
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertEqual(self.b.bot.sent[0].text, "first msg from new contact")

    async def test_finding4_handle_event_respects_event_concurrency_limit(self) -> None:
        from bridge.core import _CURRENT_EVENT_SLOT, _EventSlot

        sem = asyncio.Semaphore(2)
        active = 0
        max_active = 0

        async def slow_dispatch(ev, *, is_replay=False):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            active -= 1

        self.b._dispatch_event = slow_dispatch

        async def run_one(idx: int):
            await sem.acquire()
            slot = _EventSlot(sem, held=True)
            tok = _CURRENT_EVENT_SLOT.set(slot)
            try:
                await self.b.handle_event({
                    "cursor": str(idx),
                    "kind": "message.committed",
                    "data": {"messageId": f"mc{idx}", "threadId": f"wxid_{idx}", "origin": "live"},
                })
            finally:
                _CURRENT_EVENT_SLOT.reset(tok)
                if slot.held:
                    slot.held = False
                    sem.release()

        await asyncio.gather(*(run_one(i) for i in range(4)))
        self.assertEqual(max_active, 2)

    async def test_finding5_outbox_step_reads_fresh_merged_payload_and_refreshes_time(self) -> None:
        # Enqueue session A (slow) and session B (contact.updated v1)
        self.b.store.enqueue_outbox(
            "wxid_alice", "message.committed",
            {"kind": "message.committed", "data": {"messageId": "slow_a", "threadId": "wxid_alice", "origin": "live"}},
            dedupe_key="msg:slow_a", created_at=100.0, next_retry_at=100.0,
        )
        self.b.store.enqueue_outbox(
            "wxid_bob", "contact.updated",
            {"kind": "contact.updated", "data": {"contactId": "wxid_bob", "version": 1}},
            dedupe_key="contact:wxid_bob", replace_on_dedupe=True, created_at=100.0, next_retry_at=100.0,
        )
        self.b._dirty_outbox_sessions.update({"wxid_alice", "wxid_bob"})

        dispatched: list[dict] = []

        async def fake_dispatch(ev, *, is_replay=False):
            dispatched.append(ev)
            if ev["kind"] == "message.committed":
                # While session A is running, session B receives a merged update (version 2)!
                self.b.store.enqueue_outbox(
                    "wxid_bob", "contact.updated",
                    {"kind": "contact.updated", "data": {"contactId": "wxid_bob", "version": 2}},
                    dedupe_key="contact:wxid_bob", replace_on_dedupe=True, created_at=101.0, next_retry_at=100.0,
                )

        self.b._dispatch_event = fake_dispatch
        await self.b._outbox_step(now=105.0)
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[1]["data"]["version"], 2)

    async def test_finding6_inflight_album_failure_blocks_following_text_from_overtaking(self) -> None:
        self.b._wx_group_idle = 0.02
        self.b._wx_group_max_wait = 0.05
        self.b.bot.album_returns_list = True
        for i in (1, 2):
            self.daemon.messages[f"ord{i}"] = {
                "id": f"ord{i}", "threadId": "wxid_alice", "serverId": str(800 + i),
                "type": 3, "body": "", "direction": "incoming", "createdAt": "2026-12-22T12:00:00Z",
                "mediaGroup": {"id": "grp-ord", "count": 2, "type": "image"},
            }
        self.daemon.messages["ord_txt"] = {
            "id": "ord_txt", "threadId": "wxid_alice", "serverId": "803",
            "type": 1, "body": "after-album-text", "direction": "incoming", "createdAt": "2026-12-22T12:00:01Z",
        }

        # Album hits FloodWait (NOT global outage!) so only session wxid_alice is deferred
        orig_send_file = self.b.bot.send_file
        fail_album = True

        async def flood_album(chat, file, **kw):
            if fail_album:
                raise errors.FloodWaitError(request=None, capture=10)
            return await orig_send_file(chat, file, **kw)

        self.b.bot.send_file = flood_album

        # Both album items arrive -> spawns background flush task; text arrives immediately right behind it
        await self.event("ord1", "wxid_alice")
        await self.event("ord2", "wxid_alice")
        await self.event("ord_txt", "wxid_alice")

        # Text MUST NOT have overtaken the failed album, and single-session FloodWait MUST NOT trip global outage!
        self.assertEqual([m.text for m in self.b.bot.sent if m.text], [])
        self.assertEqual(self.b.store.outbox_count(), 3)
        self.assertEqual(self.b._tg_outage_streak, 0)

    async def test_finding7_monitor_failed_notify_does_not_suppress_replayed_signout_alert(self) -> None:
        acc_state = {"authenticated": False, "connection": "offline"}

        async def fake_account_info():
            return dict(acc_state)

        self.b.wx.account_info = fake_account_info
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

        # Event queues auth_required during outage
        await self.b.handle_event({
            "cursor": "20", "kind": "account.connection", "data": {"state": "auth_required"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)

        # Before Telegram recovers, wechat_monitor calls _on_wx_signed_out() with raise_transient=False
        await self.b._on_wx_signed_out()
        self.assertFalse(self.b._wx_signed_out_notified)

        # Telegram recovers -> queued event MUST still deliver the sign-out alert!
        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("退出登录", self.b.bot.sent[0].text)
        self.assertTrue(self.b._wx_signed_out_notified)

    async def test_finding8_pending_group_card_refresh_and_remove_propagate_transient_errors(self) -> None:
        self.b._pending_group_msgs["wxid_unbound"] = [
            {"id": "u1", "threadId": "wxid_unbound", "serverId": "11", "type": 1, "body": "hi"},
            {"id": "u2", "threadId": "wxid_unbound", "serverId": "12", "type": 1, "body": "yo"},
        ]
        self.b._pending_group_cards["wxid_unbound"] = 444
        self.daemon.threads["wxid_unbound"] = {"id": "wxid_unbound", "kind": "direct", "displayName": "Unbound"}

        async def down_edit(*a, **kw):
            raise httpx.ConnectError("down")

        self.b.bot.edit_message = down_edit

        with self.assertRaises(httpx.ConnectError):
            await self.b._refresh_pending_group_msg(
                "wxid_unbound", {"id": "u1", "threadId": "wxid_unbound", "serverId": "11", "type": 1, "body": "hi2"},
            )
        # Card ID must NOT be discarded on transient error!
        self.assertEqual(self.b._pending_group_cards.get("wxid_unbound"), 444)

        with self.assertRaises(httpx.ConnectError):
            await self.b._remove_pending_group_msg("wxid_unbound", "u1")
        self.assertEqual(self.b._pending_group_cards.get("wxid_unbound"), 444)

    async def test_finding9_group_updated_coalescing_preserves_members_refreshed_and_non_silent(self) -> None:
        self.b._save_group_snapshot(
            "100@chatroom", name="Dev", members={"wxid_alice": "Alice"}, in_group=True,
        )
        self.daemon.threads["100@chatroom"] = {
            "id": "100@chatroom", "kind": "group", "name": "Dev", "displayName": "Dev",
            "isInGroup": True, "memberCount": 2,
        }
        self.daemon.group_members["100@chatroom"] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob"},
        ]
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

        # First event has real member refresh; second event during outage is silent/metadata-only!
        await self.b.handle_event({
            "cursor": "21", "kind": "group.updated",
            "data": {"groupId": "100@chatroom", "membersRefreshed": True, "source": "remote_sync"},
        })
        await self.b.handle_event({
            "cursor": "22", "kind": "group.updated",
            "data": {"groupId": "100@chatroom", "membersRefreshed": False, "source": "local_cache"},
        })
        self.assertEqual(self.b.store.outbox_count(), 1)

        tg_down = False
        await self._drain_all()
        self.assertEqual(self.b.store.outbox_count(), 0)
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIn("Bob", self.b.bot.sent[0].text)

    def test_finding10_httpcore_socks_errors_classified_transient(self) -> None:
        import httpcore

        for exc in (
            httpcore.ConnectError("socks refused"),
            httpcore.ConnectTimeout("socks timeout"),
            httpcore.ReadTimeout("socks read timeout"),
            httpcore.RemoteProtocolError("socks reset"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(is_transient_tg_error(exc))


if __name__ == "__main__":
    unittest.main()
