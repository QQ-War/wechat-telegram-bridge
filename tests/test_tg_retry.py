"""Tests for Telegram delivery retry outbox (Issue #6)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from telethon import errors

from bridge.botapi import BotApiClient, BotApiFileTooBigError
from bridge.config import BridgeConfig, load_config
from bridge.outbox import (
    compute_probe_backoff,
    compute_row_backoff,
    flood_wait_seconds,
    is_tg_writing_event,
    is_transient_tg_error,
    outbox_dedupe_spec,
)
from bridge.wechat import WeChatClient, WeChatError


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


if __name__ == "__main__":
    unittest.main()
