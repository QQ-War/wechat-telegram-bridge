"""Tests for exact own-wxid resolution via GET /profile (agent-wechat >= 4.10.0)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.wechat import WeChatClient, WeChatError
from tests.fakes import ACC, OWNER, FakeBot, FakeDaemon, FakeUser, LoginDaemon, tg_event


def _make_bridge(tmp: str, daemon, *, web_app_url: str = "") -> Bridge:
    cfg = Config(
        wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
        telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
        bridge=BridgeConfig(data_dir=tmp, mode="groups", sync_avatar=False, web_app_url=web_app_url),
        path=Path(tmp) / "config.toml",
    )
    b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
    b.bot_me = SimpleNamespace(id=777, username="mybot")
    b.me = SimpleNamespace(id=OWNER)
    b.owner_id = OWNER
    b._bot_pair_wait = 0.0
    b.tg_ready.set()
    b.wx_ready = True
    return b


class OwnProfileClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_own_profile_requests_get_and_refresh_query(self):
        daemon = FakeDaemon()
        daemon.self_wxid = "wxid_exact_410"
        wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            cached = await wx.own_profile()
            self.assertEqual(cached["username"], "wxid_exact_410")
            self.assertEqual(cached["accountId"], ACC)

            fresh = await wx.own_profile(refresh=True)
            self.assertEqual(fresh["username"], "wxid_exact_410")

            self.assertEqual(daemon.profile_requests, [{}, {"refresh": "true"}])

            daemon.profile_error = (404, "not_found")
            with self.assertRaises(WeChatError) as ctx:
                await wx.own_profile()
            self.assertEqual(ctx.exception.status, 404)
            self.assertEqual(ctx.exception.code, "not_found")
        finally:
            await wx.http.aclose()

    async def test_own_cover_get_and_upload_contract(self):
        daemon = FakeDaemon()
        wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            # 404 own_cover_not_set -> None
            self.assertIsNone(await wx.own_cover())

            jpeg = b"\xff\xd8\xff\xe0" + b"cover-bytes"
            updated = await wx.upload_own_cover(jpeg, content_type="image/jpeg", offset=-0.35)
            self.assertTrue(updated["cover"]["available"])
            self.assertEqual(updated["cover"]["offset"], -3500)
            self.assertEqual(updated["cover"]["revision"], "rev-1")
            self.assertEqual(daemon.cover_uploads, [(jpeg, "image/jpeg", "-0.35")])

            got = await wx.own_cover()
            self.assertEqual(got, (jpeg, "image/jpeg"))

            # own_avatar: 404 own_avatar_not_set -> None; when set -> (bytes, mime)
            daemon.own_avatar_missing = True
            self.assertIsNone(await wx.own_avatar())
            daemon.own_avatar_missing = False
            av_png = b"\x89PNG\r\n\x1a\n" + b"own-avatar-bytes"
            daemon.own_avatar = (av_png, "image/png")
            self.assertEqual(await wx.own_avatar(), (av_png, "image/png"))
        finally:
            await wx.http.aclose()


class SelfWxidResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.self_wxid = "wxid_exact_me"
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.b = _make_bridge(self.tmp.name, self.daemon, web_app_url="https://bridge.example")
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_resolve_self_wxid_uses_get_profile_without_outgoing_messages(self):
        self.assertEqual(self.b._self_wxid, "")
        self.assertIsNone(self.b.store.get("self_wxid"))

        # Even with no outgoing messages anywhere, _resolve_self_wxid learns exact wxid from GET /profile.
        uid = await self.b._resolve_self_wxid()
        self.assertEqual(uid, "wxid_exact_me")
        self.assertEqual(self.b._self_wxid, "wxid_exact_me")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_exact_me")
        self.assertEqual(self.daemon.profile_requests, [{}])

        # Second call uses cached value without hitting GET /profile again.
        uid2 = await self.b._resolve_self_wxid()
        self.assertEqual(uid2, "wxid_exact_me")
        self.assertEqual(len(self.daemon.profile_requests), 1)

    async def test_pat_me_and_moments_me_work_before_any_outgoing_message(self):
        self.b.store.link("123@chatroom", -900, "Team")
        self.daemon.group_members["123@chatroom"] = [
            {"id": "wxid_exact_me", "displayName": "Me"},
            {"id": "wxid_alice", "displayName": "Alice"},
        ]

        # /pat me resolves self_wxid via GET /profile immediately without needing prior sent messages.
        await self.b.on_tg_message(tg_event(-900, 10, "/pat me"))
        self.assertEqual(self.b._self_wxid, "wxid_exact_me")
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {"kind": "pat", "threadId": "123@chatroom", "userId": "wxid_exact_me"})

        # Reset and verify /moments me also resolves via GET /profile without a thread_id.
        self.b._self_wxid = ""
        self.b.store.set("self_wxid", "")
        self.daemon.profile_requests.clear()
        ev = SimpleNamespace(
            chat_id=OWNER,
            sender_id=OWNER,
            raw_text="/moments me",
            replies=[],
        )

        async def _reply(text, **kw):
            ev.replies.append((text, kw))

        ev.reply = _reply
        await self.b.cmd_moments(ev, "me")
        self.assertEqual(self.b._self_wxid, "wxid_exact_me")
        self.assertEqual(len(self.daemon.profile_requests), 1)
        self.assertTrue(ev.replies)
        self.assertIn("我的朋友圈", ev.replies[-1][1]["buttons"][0][0].text)

    async def test_resolve_self_wxid_does_not_fall_back_to_thread_messages(self):
        self.daemon.profile_error = (409, "profile_unavailable")
        self.daemon.add_message("m1", "123@chatroom", "hello", direction="outgoing", sender="wxid_legacy_me")

        uid = await self.b._resolve_self_wxid()
        self.assertEqual(uid, "")
        self.assertEqual(self.b._self_wxid, "")
        self.assertIsNone(self.b.store.get("self_wxid"))
        self.assertEqual(len(self.daemon.profile_requests), 1)

    async def test_resolve_self_wxid_rejects_empty_or_group_username_from_profile(self):
        self.daemon.own_profile_override = {"username": "999@chatroom"}
        self.assertEqual(await self.b._resolve_self_wxid(), "")
        self.assertEqual(self.b._self_wxid, "")
        self.assertEqual(len(self.daemon.profile_requests), 1)

        self.daemon.own_profile_override = {"username": "   "}
        self.assertEqual(await self.b._resolve_self_wxid(), "")
        self.assertEqual(self.b._self_wxid, "")
        self.assertEqual(len(self.daemon.profile_requests), 2)

    async def test_outgoing_message_does_not_guess_or_clobber_self_wxid(self):
        self.b.store.link("123@chatroom", -900, "Team")
        self.daemon.add_message("o1", "123@chatroom", "hi", direction="outgoing", sender="wxid_from_msg")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed", "data": {
            "messageId": "o1", "threadId": "123@chatroom", "origin": "live", "direction": "outgoing"}})
        self.assertEqual(self.b._self_wxid, "")
        self.assertIsNone(self.b.store.get("self_wxid"))

        # Authoritative GET /profile lookup populates self_wxid and later outgoing echoes cannot change it.
        self.assertEqual(await self.b._resolve_self_wxid(), "wxid_exact_me")
        self.daemon.add_message("o2", "123@chatroom", "hi2", direction="outgoing", sender="wxid_other")
        await self.b.handle_event({"cursor": "2", "kind": "message.committed", "data": {
            "messageId": "o2", "threadId": "123@chatroom", "origin": "live", "direction": "outgoing"}})
        self.assertEqual(self.b._self_wxid, "wxid_exact_me")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_exact_me")

    async def test_sync_self_wxid_overrides_stale_stored_account_and_invalidates_webapp_caches(self):
        self.b._self_wxid = "wxid_old_account"
        self.b.store.set("self_wxid", "wxid_old_account")
        self.b.web_app._avatar_cache["wxid_old_account"] = (b"img", "image/jpeg", 9999999999.0)
        self.b.web_app._directory_cache = ({"items": []}, 9999999999.0)

        uid = await self.b._sync_self_wxid()
        self.assertEqual(uid, "wxid_exact_me")
        self.assertEqual(self.b._self_wxid, "wxid_exact_me")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_exact_me")
        self.assertNotIn("wxid_old_account", self.b.web_app._avatar_cache)
        self.assertIsNone(self.b.web_app._directory_cache)

    async def test_contact_updated_evicts_avatar_caches_and_bumps_url_version_once(self):
        self.b._self_wxid = "wxid_exact_me"
        self.b.web_app._avatar_cache["wxid_alice"] = (b"old-alice", "image/jpeg", 9999999999.0)
        self.b.web_app._own_avatar_cache = ("acc1:wxid_exact_me", "r1", b"old-me", "image/png", 9999999999.0)
        self.b.web_app._own_cover_cache = ("acc1:wxid_exact_me", "c1", b"old-cov", "image/jpeg", 9999999999.0)

        # Remote own-profile sync (agent-wechat v4.10.0 #1313) clears own avatar + cover and bumps version once
        await self.b.handle_event({
            "cursor": "10",
            "kind": "contact.updated",
            "data": {"contactId": "wxid_exact_me", "source": "remote_sync"},
        })
        self.assertIsNone(self.b.web_app._own_avatar_cache)
        self.assertIsNone(self.b.web_app._own_cover_cache)
        self.assertEqual(self.b.web_app._avatar_versions.get("wxid_exact_me"), 1)
        self.assertEqual(
            self.b.web_app._append_avatar_ver("/contact/c1/avatar/wxid_exact_me?ticket=t", "wxid_exact_me"),
            "/contact/c1/avatar/wxid_exact_me?ticket=t&v=1",
        )

        # Friend contact.updated evicts cached friend avatar and bumps friend URL version
        await self.b.handle_event({
            "cursor": "11",
            "kind": "contact.updated",
            "data": {"contactId": "wxid_alice"},
        })
        self.assertNotIn("wxid_alice", self.b.web_app._avatar_cache)
        self.assertEqual(self.b.web_app._avatar_versions.get("wxid_alice"), 1)
        self.assertEqual(
            self.b.web_app._append_avatar_ver("/directory/main/avatar/wxid_alice?ticket=t", "wxid_alice"),
            "/directory/main/avatar/wxid_alice?ticket=t&v=1",
        )

    async def test_own_avatar_direct_profile_path_in_cache_only_and_bot_card_helpers(self):
        own_png = b"\x89PNG\r\n\x1a\n" + b"direct-own-avatar"
        self.b._self_wxid = "wxid_exact_me"
        self.daemon.own_avatar = (own_png, "image/png")
        self.daemon.own_avatar_get_requests = 0

        # Directory cache_only=True path still serves own avatar directly via GET /profile/avatar
        got = await self.b.web_app._get_history_avatar("wxid_exact_me", cache_only=True)
        self.assertEqual(got, (own_png, "image/png"))
        self.assertEqual(self.daemon.own_avatar_get_requests, 1)

        # Bot-side card/avatar helper also reads own avatar via GET /profile/avatar
        card_bytes = await self.b._fetch_avatar_bytes("wxid_exact_me")
        self.assertEqual(card_bytes, own_png)
        self.assertEqual(self.daemon.own_avatar_get_requests, 2)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])


class LoginSelfWxidSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = LoginDaemon()
        self.daemon.self_wxid = "wxid_after_login"
        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=""),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self.tmp.name, mode="groups", sync_avatar=False),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.owner_id = 42
        self.b.login_poll_interval = 0
        self.b.bot.deleted = []

        async def _del(_chat, ids):
            self.b.bot.deleted.extend(ids)

        self.b.bot.delete_messages = _del
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_ensure_wechat_syncs_self_wxid_after_qr_login(self):
        await self.b.ensure_wechat()
        self.assertTrue(self.b.wx_ready)
        self.assertEqual(self.b._self_wxid, "wxid_after_login")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_after_login")
        self.assertEqual(len(self.daemon.profile_requests), 1)

    async def test_ensure_wechat_syncs_self_wxid_when_already_authenticated_and_overrides_stale(self):
        self.daemon.accounts = [{"id": ACC, "alias": "me"}]
        self.daemon.authenticated = True
        self.daemon.connected = True
        self.b._self_wxid = "wxid_stale_prev"
        self.b.store.set("self_wxid", "wxid_stale_prev")

        await self.b.ensure_wechat()
        self.assertTrue(self.b.wx_ready)
        self.assertEqual(self.b._self_wxid, "wxid_after_login")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_after_login")

    async def test_ensure_wechat_tolerates_transient_profile_error(self):
        self.daemon.accounts = [{"id": ACC, "alias": "me"}]
        self.daemon.authenticated = True
        self.daemon.connected = True
        self.daemon.profile_error = (409, "profile_unavailable")
        self.b._self_wxid = "wxid_kept_from_store"
        self.b.store.set("self_wxid", "wxid_kept_from_store")

        await self.b.ensure_wechat()
        self.assertTrue(self.b.wx_ready)
        self.assertEqual(self.b._self_wxid, "wxid_kept_from_store")
        self.assertEqual(len(self.daemon.profile_requests), 1)

    async def test_silent_auto_relogin_syncs_self_wxid(self):
        self.daemon.accounts = [{"id": ACC, "alias": "me"}]
        self.daemon.ops = [{"state": "succeeded", "result": {}}]
        self.daemon.self_wxid = "wxid_silent_relogin"
        self.b.wx.account = ACC
        self.b.wx_ready = True
        self.b.wx_state = "signed_out"

        ok, reason = await self.b._attempt_silent_wechat_login()
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertEqual(self.b._self_wxid, "wxid_silent_relogin")
        self.assertEqual(self.b.store.get("self_wxid"), "wxid_silent_relogin")
        self.assertEqual(len(self.daemon.profile_requests), 1)
