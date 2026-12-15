"""Tests for outbound WeChat typing & voice-recording indicators (agent-wechat >= 4.8.0)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from telethon import types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from bridge.wechat import WeChatClient, is_typing_supported_thread
from tests.fakes import ACC, FORUM, OWNER, FakeBot, FakeDaemon, FakeUser, tg_event


class TypingFilterAndClientTests(unittest.IsolatedAsyncioTestCase):
    def test_is_typing_supported_thread_matches_upstream_rules(self):
        self.assertTrue(is_typing_supported_thread("wxid_alice"))
        self.assertTrue(is_typing_supported_thread("alice_custom_alias"))
        self.assertFalse(is_typing_supported_thread("wxid_me", own_username="wxid_me"))
        self.assertFalse(is_typing_supported_thread("12345@chatroom"))
        self.assertFalse(is_typing_supported_thread("99999@im.chatroom"))
        self.assertFalse(is_typing_supported_thread("7881300@openim"))
        self.assertFalse(is_typing_supported_thread("gh_123456"))
        self.assertFalse(is_typing_supported_thread("filehelper"))
        self.assertFalse(is_typing_supported_thread("weixin"))
        self.assertFalse(is_typing_supported_thread("notifymessage"))
        self.assertFalse(is_typing_supported_thread(""))
        self.assertFalse(is_typing_supported_thread(None))
        self.assertFalse(is_typing_supported_thread("bad\nid"))
        self.assertFalse(is_typing_supported_thread("x" * 257))

    def test_config_typing_indicator_default_and_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.toml"
            cfg_default = load_config(p, environ={
                "WECHAT_TOKEN": "tok",
                "TG_BOT_TOKEN": "1:b",
            })
            self.assertTrue(cfg_default.bridge.typing_indicator)
            self.assertEqual(cfg_default.bridge.max_media_mb, 512)

            cfg_off = load_config(p, environ={
                "WECHAT_TOKEN": "tok",
                "TG_BOT_TOKEN": "1:b",
                "TYPING_INDICATOR": "false",
            })
            self.assertFalse(cfg_off.bridge.typing_indicator)
            with self.assertRaises(ValueError):
                BridgeConfig(typing_indicator="yes")  # type: ignore[arg-type]

    async def test_wechat_client_set_thread_typing_sends_put_and_validates_mode(self):
        daemon = FakeDaemon()
        daemon.daemon_version = "4.8.0"
        wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            res = await wx.set_thread_typing("wxid_alice", active=True, mode="typing")
            self.assertEqual(res, {
                "threadId": "wxid_alice",
                "active": True,
                "mode": "typing",
                "delivered": True,
                "status": "sent",
            })
            res2 = await wx.set_thread_typing("wxid_alice", active=False, mode="recording")
            self.assertFalse(res2["active"])
            self.assertEqual(res2["mode"], "recording")
            self.assertEqual(daemon.typing_calls, [
                ("wxid_alice", {"active": True, "mode": "typing"}),
                ("wxid_alice", {"active": False, "mode": "recording"}),
            ])
            with self.assertRaises(ValueError):
                await wx.set_thread_typing("wxid_alice", active=True, mode="invalid")
        finally:
            await wx.http.aclose()


class OutboundTypingBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.daemon_version = "4.8.0"
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_thread("wxid_bob", "Bob", kind="direct")
        self.daemon.add_thread("12345@chatroom", "周末群", kind="group")
        self.daemon.add_thread("7881300@openim", "企微同事", kind="direct")

        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self.tmp.name, mode="groups", sync_avatar=False),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.bot = FakeBot()
        self.user = FakeUser()
        self.b = Bridge(cfg, bot_client=self.bot, user_client=self.user)
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=OWNER)
        self.b.owner_id = OWNER
        self.b._self_wxid = "wxid_me"
        self.b._bot_pair_wait = 0.0
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._read_retry_delays = ()
        await self.b.wx.resolve_account()

        self.b._typing_refresh_seconds = 0.5
        self.b._typing_idle_seconds = 0.08
        self.b.store.link("wxid_alice", -501, "Alice")
        self.b.store.link("12345@chatroom", -502, "👥 周末群")
        self.b.store.link("7881300@openim", -503, "企微同事")
        self.b.forum_chat = FORUM
        self.b.store.link_topic("wxid_bob", FORUM, 3001, "Bob")

    async def asyncTearDown(self):
        await self._drain_bg()
        await self.b.wx.http.aclose()
        self.b.store.close()
        self.tmp.cleanup()

    async def _drain_bg(self) -> None:
        while True:
            pending = [t for t in list(self.b._bg_tasks) if not t.done()]
            if not pending:
                await asyncio.sleep(0)
                pending = [t for t in list(self.b._bg_tasks) if not t.done()]
                if not pending:
                    break
            await asyncio.gather(*pending, return_exceptions=True)

    async def test_basic_group_typing_and_recording_throttle_and_cancel(self):
        upd_type = types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        )
        await self.b.on_tg_typing(upd_type)
        # Immediate duplicate within refresh window is throttled
        await self.b.on_tg_typing(upd_type)
        self.assertEqual(self.daemon.typing_calls, [("wxid_alice", {"active": True, "mode": "typing"})])

        # Mode switch (typing -> recording) bypasses throttle immediately
        upd_rec = types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageRecordAudioAction(),
        )
        await self.b.on_tg_typing(upd_rec)
        self.assertEqual(self.daemon.typing_calls[-1], ("wxid_alice", {"active": True, "mode": "recording"}))

        # Cancel clears immediately using last active mode ("recording")
        upd_cancel = types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageCancelAction(),
        )
        await self.b.on_tg_typing(upd_cancel)
        self.assertEqual(self.daemon.typing_calls[-1], ("wxid_alice", {"active": False, "mode": "recording"}))

    async def test_forum_topic_typing_resolves_topic_and_auto_clears_on_idle(self):
        self.b.topics = True
        channel_id = abs(FORUM) - 10 ** 12
        upd = types.UpdateChannelUserTyping(
            channel_id=channel_id,
            from_id=types.PeerUser(OWNER),
            action=types.SendMessageTypingAction(),
            top_msg_id=3001,
        )
        await self.b.on_tg_typing(upd)
        self.assertEqual(self.daemon.typing_calls, [("wxid_bob", {"active": True, "mode": "typing"})])

        # Idle timeout clears automatically
        await self._drain_bg()
        self.assertEqual(self.daemon.typing_calls, [
            ("wxid_bob", {"active": True, "mode": "typing"}),
            ("wxid_bob", {"active": False, "mode": "typing"}),
        ])

    async def test_supergroup_non_forum_and_media_send_clears_recording(self):
        from tests.test_media_groups import _tg_media_event

        sg_chat = -1001234567890
        self.b.store.link("wxid_bob", sg_chat, "Bob SG")
        upd = types.UpdateChannelUserTyping(
            channel_id=1234567890,
            from_id=types.PeerUser(OWNER),
            action=types.SendMessageRecordAudioAction(),
        )
        await self.b.on_tg_typing(upd)
        self.assertEqual(self.daemon.typing_calls, [("wxid_bob", {"active": True, "mode": "recording"})])

        # Sending a photo clears active recording indicator explicitly with active=False
        await self.b.on_tg_message(_tg_media_event(sg_chat, 88, kind="photo"))
        await self._drain_bg()
        self.assertEqual(self.daemon.typing_calls, [
            ("wxid_bob", {"active": True, "mode": "recording"}),
            ("wxid_bob", {"active": False, "mode": "recording"}),
        ])

    async def test_ignores_non_owner_disabled_flag_and_unsupported_threads(self):
        # Non-owner sender
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(9999), action=types.SendMessageTypingAction(),
        ))
        # Group chat (@chatroom)
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=502, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        ))
        # WeCom contact (@openim)
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=503, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        ))
        # Disabled config flag
        self.b.cfg.bridge.typing_indicator = False
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        ))
        self.assertEqual(self.daemon.typing_calls, [])

    async def test_text_send_cancels_idle_clear_and_old_daemon_caches_unsupported(self):
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        ))
        # Sending a text message cancels local idle timer without firing a redundant active=False
        await self.b.on_tg_message(tg_event(-501, 10, "hello"))
        await self._drain_bg()
        self.assertEqual(self.daemon.typing_calls, [("wxid_alice", {"active": True, "mode": "typing"})])

        # Old daemon 404 caches _wx_typing_supported = False and stops further requests
        self.daemon.typing_calls.clear()
        self.daemon.typing_error = (404, "not_found")
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        ))
        self.assertFalse(self.b._wx_typing_supported)
        await self.b.on_tg_typing(types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageRecordAudioAction(),
        ))
        self.assertEqual(len(self.daemon.typing_calls), 1)


if __name__ == "__main__":
    unittest.main()
