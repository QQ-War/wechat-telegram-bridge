"""Tests for WeChat 49/19 chat-history cards, Mini App viewer, and native Telegram forwarding."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import httpx
from PIL import Image

from bridge import cards
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import (
    enrich_history_items_from_sources,
    extract_channels_meta,
    format_chat_history_chunks,
    history_items_from_sources,
    parse_chat_history,
    quote_inline_text,
    quote_msg_summary,
)
from bridge.wechat import can_combine_message, can_forward_message
from tests.fakes import AVATAR, FakeBot, FakeDaemon, FakeUser, _AiohttpDrainResetProbe, _png, tg_event


def _make_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    params = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(params)


class ChatHistoryParsingAndCardTests(unittest.TestCase):
    def test_parse_nested_media_multiline_and_emoji_history(self):
        msg = {
            "type": 49,
            "appMessageType": 19,
            "chatHistory": {
                "title": "群聊的聊天记录",
                "truncated": True,
                "items": [
                    {
                        "id": "0",
                        "kind": "text",
                        "senderName": "示例科技项目对接（小吴）",
                        "senderId": "wxid_demo_wu",
                        "sentAt": "2026-12-03T11:45:00+08:00",
                        "text": "这份第三季度的明细还没含运费[微笑]\n第二行补充说明 https://example.com:8080/a",
                    },
                    {
                        "id": "1",
                        "kind": "image",
                        "senderName": "示例科技项目对接（小吴）",
                        "senderId": "wxid_demo_wu",
                    },
                    {
                        "id": "2",
                        "kind": "chat_history",
                        "senderName": "演示账号小七",
                        "title": "星河和小七的聊天记录",
                        "unavailable": "depth_limit",
                        "items": [
                            {"id": "2_0", "kind": "text", "senderName": "星河", "text": "我在文档里看到一个示例配置项"},
                            {"id": "2_1", "kind": "text", "senderName": "演示账号小七", "text": "直接搜名字就行"},
                        ],
                    },
                    {
                        "id": "3",
                        "kind": "text",
                        "senderName": "演示账号小七",
                        "text": "需要补充",
                    },
                ],
            },
        }
        parsed = parse_chat_history(msg)
        self.assertEqual(parsed.title, "群聊的聊天记录")
        self.assertFalse(parsed.unavailable)
        self.assertTrue(parsed.truncated)
        self.assertEqual(len(parsed.items), 4)

        self.assertEqual(parsed.items[0].sender, "示例科技项目对接（小吴）")
        self.assertEqual(parsed.items[0].sender_id, "wxid_demo_wu")
        self.assertIn("第二行补充说明 https://example.com:8080/a", parsed.items[0].text)
        self.assertTrue(parsed.items[1].has_media)
        self.assertEqual(parsed.items[1].kind, "image")
        self.assertEqual(parsed.items[2].nested_title, "星河和小七的聊天记录")
        self.assertEqual(len(parsed.items[2].nested_items), 2)
        self.assertEqual(parsed.items[2].nested_items[0].item_id, "2_0")
        self.assertIn("层级上限", parsed.items[2].nested_note)
        self.assertEqual(parsed.items[3].text, "需要补充")

        previews = parsed.preview_lines(max_items=4)
        self.assertEqual(len(previews), 4)
        self.assertIn("🙂", previews[0])
        self.assertEqual(previews[1], "示例科技项目对接（小吴）: [图片]")
        self.assertEqual(previews[2], "演示账号小七: [聊天记录] 星河和小七的聊天记录")

    def test_render_chat_history_card_png(self):
        with mock.patch("bridge.cards._font_paths", return_value=(None, None, None, False)):
            # CJK text without CJK font returns None so caller falls back to compact HTML + Mini App button
            self.assertIsNone(cards.render_chat_history_card(
                title="群聊的聊天记录",
                preview_lines=["张三: 你好"],
                item_count=1,
            ))
            # Pure-ASCII chat history renders cleanly even on hosts without CJK fonts
            ascii_png = cards.render_chat_history_card(
                title="Project Chat History",
                preview_lines=["Alice: first line", "Bob: second line"],
                item_count=2,
            )
            self.assertIsNotNone(ascii_png)
            im_ascii = Image.open(io.BytesIO(ascii_png))
            self.assertEqual(im_ascii.width, cards.CARD_WIDTH)

        if cards._font_paths()[3]:
            png = cards.render_chat_history_card(
                title="星河·示例号和演示账号小七的聊天记录",
                preview_lines=[
                    "星河·示例号: 我在文档里看到一个示例配置项但是不知道怎么启用",
                    "演示账号小七: 直接搜名字就行",
                    "星河·示例号: 好的我看看",
                    "演示账号小七: [图片/媒体]",
                    "星河·示例号: 多余第五条",
                ],
                item_count=5,
            )
            self.assertIsNotNone(png)
            im = Image.open(io.BytesIO(png))
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.width, cards.CARD_WIDTH)
            self.assertGreater(im.height, 180)

    def test_expandable_blockquote_chunks_balance_html_tags(self):
        parsed = parse_chat_history({
            "type": 49,
            "appMessageType": 19,
            "chatHistory": {
                "title": "超长群聊记录",
                "truncated": False,
                "items": [
                    {"id": str(i), "kind": "text", "senderName": f"成员{i}", "text": "内容" * 40}
                    for i in range(60)
                ],
            },
        })
        chunks = format_chat_history_chunks(parsed, header="<b>张三</b>：\n", limit=1200)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertIn("<blockquote expandable>", chunk)
            self.assertIn("</blockquote>", chunk)
            self.assertNotIn("[Chat History]", chunk)
            self.assertEqual(chunk.count("<blockquote expandable>"), 1)
            self.assertEqual(chunk.count("</blockquote>"), 1)

    def test_quote_summaries_strip_chat_history_prefix(self):
        self.assertEqual(
            quote_inline_text({"embeddedText": "[Chat History] 群聊的聊天记录\n张三: 你好"}),
            "📜 群聊的聊天记录",
        )
        self.assertEqual(
            quote_msg_summary({
                "type": 49,
                "appMessageType": 19,
                "body": "[Chat History] 星河和小七的聊天记录\n星河: 你好",
            }),
            "📜 聊天记录 · 星河和小七的聊天记录",
        )

    def test_channels_metadata_extraction_and_source_enrichment(self):
        ch_msg = {
            "type": 49,
            "appMessageType": 51,
            "link": {
                "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                "sourceName": "示例财经号",
                "description": "季度宏观前瞻解读",
                "durationSeconds": 45,
                "url": "https://support.weixin.qq.com/security/readtemplate?t=w_upgrade",
            },
        }
        meta = extract_channels_meta(ch_msg)
        self.assertEqual(meta, {
            "author": "示例财经号",
            "description": "季度宏观前瞻解读",
            "durationSeconds": 45,
        })

        parsed = parse_chat_history({
            "type": 49,
            "appMessageType": 19,
            "chatHistory": {
                "title": "演示聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "DemoKai", "text": "看看这个"},
                    {
                        "id": "1", "kind": "channels", "senderName": "DemoKai",
                        "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                    },
                ],
            },
        })
        sources = [
            {"id": "m0", "type": 1, "senderName": "DemoKai", "body": "看看这个"},
            {"id": "m1", "type": 49, "appMessageType": 51, "senderName": "DemoKai", "channels": meta},
        ]
        enrich_history_items_from_sources(parsed.items, sources)
        self.assertEqual(
            parsed.preview_lines(max_items=4),
            ["DemoKai: 看看这个", "DemoKai: [视频号] 季度宏观前瞻解读"],
        )

        synth = history_items_from_sources(sources)
        self.assertEqual([it.item_id for it in synth], ["0", "1"])
        self.assertEqual(synth[1].source_name, "示例财经号")
        self.assertEqual(synth[1].duration_seconds, 45)
        self.assertEqual(synth[1].display_body(), "[视频号] 季度宏观前瞻解读")


class ForwardAndMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.http: aiohttp.ClientSession | None = None
        # GitHub Actions Ubuntu runners have no CJK fonts installed, so mock PNG card rendering here;
        # real font & fallback rendering is covered directly by `ChatHistoryParsingAndCardTests`.
        self._card_patcher = mock.patch(
            "bridge.cards.render_chat_history_card",
            return_value=_png(800, 220, (255, 255, 255)),
        )
        self._card_patcher.start()
        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="app",
        )

    async def make_bridge(self, **bridge_kw):
        if getattr(self, "b", None) is not None:
            if self.b.web_app is not None:
                await self.b.web_app.stop()
            await self.b.close()
            self.b.store.db.close()
        self.bot_token = "123456:secret-bot-tok"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False, **bridge_kw),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b._self_wxid = "wxid_self"
        self.b._native_fwd_debounce = 0.03
        self.b._native_fwd_max_wait = 0.2
        self.b.wx_ready = True
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()
        if self.b.web_app is not None:
            await self.b.web_app.start()
            if self.http is None:
                self.http = aiohttp.ClientSession()
            self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"

    async def asyncTearDown(self):
        self._card_patcher.stop()
        if self.http is not None:
            await self.http.close()
        if self.b.web_app is not None:
            await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    def test_forwardability_predicates_match_v390_rules(self):
        self.assertTrue(can_forward_message({"type": 1, "body": "hi"}))
        self.assertTrue(can_combine_message({"type": 1, "body": "hi"}))
        self.assertTrue(can_combine_message({"type": 3}))
        self.assertTrue(can_combine_message({"type": 48}))
        self.assertTrue(can_combine_message({"type": 49, "appMessageType": 19}))
        self.assertFalse(can_forward_message({"type": 34}))  # voice
        self.assertFalse(can_forward_message({"type": 50}))  # call
        self.assertFalse(can_forward_message({"type": 1, "recall": True}))
        self.assertFalse(can_forward_message({"type": 10000}))
        # Personal card: forwardable separately, not combinable
        card = {"type": 42, "summary": {"kind": "contact_card", "cardKind": "personal"}}
        self.assertTrue(can_forward_message(card))
        self.assertFalse(can_combine_message(card))
        # WeCom card: neither
        wecom = {"type": 42, "summary": {"kind": "contact_card", "cardKind": "wecom"}}
        self.assertFalse(can_forward_message(wecom))
        self.assertFalse(can_forward_message({"type": 66}))

    async def test_incoming_49_19_renders_card_and_miniapp_viewer_serves_auth_data_and_avatars(self):
        room = "demo_proj@chatroom"
        self.daemon.add_thread(room, "示例对账群", kind="group")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.group_members[room] = [
            {"id": "wxid_demo_wu", "displayName": "示例科技项目对接（小吴）"},
            {"id": "wxid_self", "displayName": "演示账号小七"},
        ]
        self.daemon.avatar_refreshed.extend(["wxid_demo_wu", "wxid_self"])
        self.b.store.link(room, -801, "示例对账群")

        self.daemon.add_message(
            "m_hist_1",
            room,
            (
                "[Chat History] 群聊的聊天记录\n"
                "示例科技项目对接（小吴）: 这份第三季度的明细还没含运费\n"
                "示例科技项目对接（小吴）: [Image]\n"
                "演示账号小七: 需要补充"
            ),
            type_=49,
            appMessageType=19,
            sender="wxid_demo_wu",
            server="5001",
            createdAt="2026-12-03T11:47:00+08:00",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "示例科技项目对接（小吴）", "text": "这份第三季度的明细还没含运费"},
                    {"id": "1", "kind": "image", "senderName": "示例科技项目对接（小吴）"},
                    {"id": "2", "kind": "text", "senderName": "演示账号小七", "text": "需要补充"},
                ],
            },
        )
        fake_card = _png(800, 220, (255, 255, 255))
        with mock.patch("bridge.cards.render_chat_history_card", return_value=fake_card) as card_mock:
            await self.b.handle_event({
                "cursor": "1",
                "kind": "message.committed",
                "data": {"messageId": "m_hist_1", "threadId": room, "origin": "live", "direction": "incoming"},
            })
        card_mock.assert_called_once()

        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        buttons = sent.kwargs.get("buttons")
        self.assertTrue(buttons)
        btn = buttons[0][0]
        self.assertIn("📜 查看聊天记录（3 条）", btn.text)
        url = btn.url if hasattr(btn, "url") else btn.type.url
        self.assertIn("https://t.me/mybot/app?startapp=h_", url)
        hid = url.split("startapp=h_", 1)[1]

        # Shell page via Mini App start param
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=h_{hid}") as resp:
            self.assertEqual(resp.status, 200)
            html_page = await resp.text()
            self.assertIn("聊天记录", html_page)

        # Missing initData rejected with 403
        async with self.http.post(f"{self.base}/history/{hid}/data", json={}) as resp:
            self.assertEqual(resp.status, 403)

        # Wrong Telegram user rejected with 403
        bad_init = _make_init_data(self.bot_token, 111)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": bad_init}) as resp:
            self.assertEqual(resp.status, 403)

        # Owner initData succeeds and resolves real avatar URLs
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()
        self.assertEqual(payload["title"], "群聊的聊天记录")
        # External 49/19 without recoverable original timestamps must NOT show the forward date as history date
        self.assertEqual(payload["dateText"], "")
        self.assertEqual(len(payload["items"]), 3)
        self.assertEqual(payload["items"][0]["senderId"], "wxid_demo_wu")
        self.assertTrue(payload["items"][1]["isMedia"])
        av_url = payload["items"][0]["avatarUrl"]
        self.assertTrue(av_url.startswith("/wxcall/history/"))

        # Avatar proxy serves image bytes for participant and rejects unknown wxid
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{av_url}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)

        ticket = payload["ticket"]
        async with self.http.get(f"{self.base}/history/{hid}/avatar/wxid_stranger?ticket={ticket}") as resp:
            self.assertEqual(resp.status, 403)

    async def test_history_viewer_refreshes_uncached_avatars_and_resolves_remark_friends(self):
        """Regression test: in Topics / filehelper chats where avatars were never pre-synced and a friend has
        `remark != nickname`, `/history/{hid}/data` resolves `nickname` -> `wxid` and `/avatar/{uid}` refreshes on miss."""
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact(
            "wxid_demo_chen", "陈示例", remark="陈示例", nickname="星河·示例号", relation="friend",
        )
        # Note: avatar_refreshed is intentionally EMPTY so GET /avatars/{uid} initially returns 404!
        self.assertEqual(self.daemon.avatar_refreshed, [])
        self.b.store.link("filehelper", -805, "文件传输助手")

        orig_search = self.b.wx.search_contacts

        async def summary_only_search(text: str, limit: int = 20, *, relation: str | None = None):
            # Real agent-wechat GET /contacts list summaries return id + displayName (= remark) without nickname
            rows = await orig_search(text, limit=limit, relation=relation)
            return [{"id": r["id"], "displayName": r["displayName"], "relation": r.get("relation")} for r in rows]

        self.daemon.add_message(
            "m_hist_fh",
            "filehelper",
            (
                "[Chat History] 演示账号小七和星河·示例号的聊天记录\n"
                "星河·示例号: 这一版文档草稿改完了，正在完善大纲\n"
                "演示账号小七: ?\n"
                "演示账号小七: 演示大纲？"
            ),
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="5099",
            createdAt="2026-12-03T15:01:00+08:00",
            chatHistory={
                "title": "演示账号小七和星河·示例号的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "星河·示例号", "text": "这一版文档草稿改完了，正在完善大纲"},
                    {"id": "1", "kind": "text", "senderName": "演示账号小七", "text": "?"},
                    {"id": "2", "kind": "text", "senderName": "演示账号小七", "text": "演示大纲？"},
                ],
            },
        )
        with mock.patch.object(self.b.wx, "search_contacts", side_effect=summary_only_search):
            await self.b.handle_event({
                "cursor": "5",
                "kind": "message.committed",
                "data": {"messageId": "m_hist_fh", "threadId": "filehelper", "origin": "live", "direction": "outgoing"},
            })

        sent = self.b.bot.sent[-1]
        btn = sent.kwargs["buttons"][0][0]
        url = btn.url if hasattr(btn, "url") else btn.type.url
        hid = url.split("startapp=h_", 1)[1]

        good_init = _make_init_data(self.bot_token, 999)
        with mock.patch.object(self.b.wx, "search_contacts", side_effect=summary_only_search):
            async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
                self.assertEqual(resp.status, 200)
                payload = await resp.json()

        self.assertEqual(payload["items"][0]["senderId"], "wxid_demo_chen")
        self.assertEqual(payload["items"][1]["senderId"], "wxid_self")
        av_peer = payload["items"][0]["avatarUrl"]
        av_self = payload["items"][1]["avatarUrl"]
        self.assertTrue(av_peer and av_self)

        # Peer avatar refreshes via POST /avatars/{uid}/refresh; own avatar uses GET /profile/avatar directly
        for av_path in (av_peer, av_self):
            async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{av_path}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.read(), AVATAR)
        self.assertEqual(set(self.daemon.avatar_refreshed), {"wxid_demo_chen"})
        self.assertEqual(self.daemon.own_avatar_get_requests, 1)

        # Second fetch is served from WebApp's in-memory avatar cache without hitting daemon again
        refreshes_before = len(self.daemon.avatar_refreshed)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{av_peer}") as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.daemon.avatar_refreshed), refreshes_before)

    async def test_bigxml_49_40_upgrades_to_card_when_miniapp_configured(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -802, "Alice")
        self.daemon.add_message(
            "m_big",
            "wxid_alice",
            "[Chat History] Alice和我的聊天记录\n[Chat History unavailable]",
            type_=49,
            appMessageType=40,
            server="6001",
        )
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": "m_big", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        stub = self.b.bot.sent[-1]
        self.assertIsNone(stub.file)
        self.assertIn("暂不可用", stub.text)

        self.daemon.add_message(
            "m_big",
            "wxid_alice",
            "[Chat History] Alice和我的聊天记录\nAlice: 第一条\n我: 第二条",
            type_=49,
            appMessageType=19,
            server="6001",
            chatHistory={
                "title": "Alice和我的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "Alice", "text": "第一条"},
                    {"id": "1", "kind": "text", "senderName": "我", "text": "第二条"},
                ],
            },
        )
        fake_card = _png(800, 200, (255, 255, 255))
        with mock.patch("bridge.cards.render_chat_history_card", return_value=fake_card):
            await self.b.handle_event({
                "cursor": "2",
                "kind": "message.updated",
                "data": {"messageId": "m_big", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        upgraded = self.b.bot.sent[-1]
        self.assertNotEqual(upgraded.id, stub.id)
        self.assertIsNotNone(upgraded.file)
        self.assertIn(stub.id, self.b.bot.deleted)
        self.assertIn("2 条", upgraded.kwargs["buttons"][0][0].text)

    async def test_without_miniapp_falls_back_to_expandable_blockquote(self):
        await self.make_bridge()  # no call_web_url
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -803, "Bob")
        self.daemon.add_message(
            "m_plain",
            "wxid_bob",
            "[Chat History] 聊天记录\nBob: 第一句\nBob: [Image]",
            type_=49,
            appMessageType=19,
            server="7001",
            chatHistory={
                "title": "聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "Bob", "text": "第一句"},
                    {"id": "1", "kind": "image", "senderName": "Bob"},
                ],
            },
        )
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": "m_plain", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        sent = self.b.bot.sent[-1]
        self.assertIsNone(sent.file)
        self.assertIn("<blockquote expandable>", sent.text)
        self.assertIn("[图片]", sent.text)
        self.assertNotIn("[Chat History]", sent.text)

    async def _wait_native_fwd_idle(self, chat_id: int, thread_id: str) -> None:
        """Let the debounce timer fire naturally, then wait until the serialized flush task finishes."""
        key = (chat_id, thread_id)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            batch = self.b._native_fwd_batches.get(key)
            inflight = self.b._native_fwd_inflight.get(key)
            if batch is None and (inflight is None or inflight.done()):
                return
            if inflight is not None and not inflight.done():
                await inflight
            else:
                await asyncio.sleep(0.01)

    async def test_browser_sig_fallback_and_same_thread_delivery_dedup(self):
        # Without call_web_app, history_link uses HMAC-signed /history/{hid}?sig=...
        from datetime import datetime, timezone
        from telethon import types as tl_types

        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="",
        )
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -830, "Alice")
        self.daemon.add_message("s1", "wxid_alice", "一条消息", type_=1, server="3001")
        self.daemon.add_message("s2", "wxid_alice", "二条消息", type_=1, server="3002")
        for cur, mid in (("1", "s1"), ("2", "s2")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        tg_s1, tg_s2 = self.b.bot.sent[-2], self.b.bot.sent[-1]

        self.daemon.add_message(
            "local-comb-1",
            "wxid_alice",
            "[Chat History] 聊天记录\nAlice: 一条消息\nAlice: 二条消息",
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="95001",
        )

        # Native multi-select forward into the same chat auto-combines and deletes temporary forwarded bubbles
        await self.b.on_tg_message(tg_event(
            -830, 801, tg_s1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_s1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -830, 802, tg_s2.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_s2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-830, "wxid_alice")
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.b.user.deleted[-2:], [801, 802])
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -830 and s.file is not None], [])
        card = next(s for s in self.b.user.sent if s.chat == -830 and s.file is not None)
        self.assertEqual(getattr(card.file, "name", ""), "chat-history-card.png")
        import re
        m_url = re.search(r'href="([^"]+)"', card.kwargs.get("caption") or "")
        self.assertIsNotNone(m_url)
        url = m_url.group(1)
        self.assertIn("/history/", url)
        self.assertIn("?sig=", url)
        hid_part, sig = url.rsplit("/history/", 1)[1].split("?sig=", 1)

        # Forged sig rejected, valid sig accepted
        async with self.http.post(f"{self.base}/history/{hid_part}/data", json={"sig": "bad"}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(f"{self.base}/history/{hid_part}/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

        # Outgoing SSE echo on the same thread (both local_send and live) is deduplicated via seen_wx_msg
        before = len(self.b.bot.sent)
        for origin in ("local_send", "live"):
            await self.b.handle_event({
                "cursor": "10",
                "kind": "message.committed",
                "data": {"messageId": "local-comb-1", "threadId": "wxid_alice", "origin": origin, "direction": "outgoing"},
            })
        self.assertEqual(len(self.b.bot.sent), before)

    async def test_cross_thread_native_fwd_bot_only_async_commit_and_forward_outgoing_false(self):
        """Bot-only native combine forward renders immediately from saved sources even when `forward_outgoing=False`
        and the WeChat message has not committed yet, without legacy `/fwd` prefix; later `local_send` SSE is
        suppressed as an echo, unrelated `local_send` stays dropped, and `/fwd` stays inactive."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="wxcall",
            forward_outgoing=False,
        )
        self.b.bot_only = True
        self.b.user = None

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -1009990001, "Alice")
        self.b.store.link("filehelper", -1009990002, "文件传输助手")
        self.daemon.add_message("a1", "wxid_alice", "上午好", type_=1, server="4001")
        self.daemon.add_message("a2", "wxid_alice", "文档发你了", type_=1, server="4002")
        for cur, mid in (("1", "a1"), ("2", "a2")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        tg_a1, tg_a2 = self.b.bot.sent[-2], self.b.bot.sent[-1]

        # Legacy `/fwd` command is ignored (no picker panel opened, nothing forwarded)
        sent_before_cmd = len(self.b.bot.sent)
        await self.b.on_tg_message(tg_event(-1009990001, 900, "/fwd@mybot"))
        self.assertEqual(len(self.b.bot.sent), sent_before_cmd)
        self.assertEqual(len(self.daemon.forwards), 0)

        # Native multi-select forward into filehelper; deliberately do NOT add `local-comb-1` yet
        await self.b.on_tg_message(tg_event(
            -1009990002, 901, tg_a1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_a1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -1009990002, 902, tg_a2.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_a2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-1009990002, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertIn(901, self.b.bot.deleted)
        self.assertIn(902, self.b.bot.deleted)
        # Bot-only mode renders immediately from saved sources without waiting for SSE or adding `我（转发）：`
        fh_sent = [s for s in self.b.bot.sent if s.chat == -1009990002]
        self.assertEqual(len(fh_sent), 1)
        self.assertIsNotNone(fh_sent[0].file)
        self.assertEqual(getattr(fh_sent[0].file, "name", ""), "chat-history-card.png")
        self.assertNotIn("我", fh_sent[0].kwargs.get("caption") or "")
        self.assertIn("查看聊天记录（2 条）", fh_sent[0].kwargs["buttons"][0][0].text)

        # When agent-wechat later commits `local-comb-1` via SSE, it must be suppressed as an echo (no duplicate)
        self.daemon.add_message(
            "local-comb-1",
            "filehelper",
            "[Chat History] Alice的聊天记录\nAlice: 上午好\nAlice: 文档发你了",
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="95001",
        )
        await self.b.handle_event({
            "cursor": "30",
            "kind": "message.committed",
            "data": {"messageId": "local-comb-1", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        self.assertEqual(len([s for s in self.b.bot.sent if s.chat == -1009990002]), 1)

        # Unrelated `origin="local_send"` outgoing message without forward registration must still be dropped
        self.daemon.add_message(
            "local-unrelated", "filehelper", "should not echo", type_=1,
            direction="outgoing", sender="wxid_self", server="99999",
        )
        await self.b.handle_event({
            "cursor": "31",
            "kind": "message.committed",
            "data": {"messageId": "local-unrelated", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        self.assertEqual(len([s for s in self.b.bot.sent if s.chat == -1009990002]), 1)

    async def test_native_tg_forward_multi_select_auto_combines_and_replaces_with_user_owned_card(self):
        """Selecting multiple bridged messages and using Telegram's native Forward auto-combines them into 49/19,
        deletes the individual forwarded bubbles before sending a user-owned chat-history card (via `self.user`,
        never `self.bot`, with a clickable Mini App caption link), suppresses self-send & SSE echoes, resists
        `message.updated` bot overwrite, supports delete-to-recall, and preserves inline images in the Mini App."""
        import re
        from datetime import datetime, timezone
        from telethon import types as tl_types

        room = "team@chatroom"
        self.daemon.add_thread(room, "产品群", kind="group")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.group_members[room] = [{"id": "wxid_alice", "displayName": "Alice"}]
        self.b.store.link(room, -850, "产品群")
        self.b.store.link("filehelper", -851, "文件传输助手")

        pic_png = _png(160, 100, (230, 240, 255))
        # 1) Two incoming WeChat messages relayed to Telegram (-850) + one user-sent message (-850 -> WeChat)
        self.daemon.add_message(
            "nf1", room, "方案见下图", type_=1, sender="wxid_alice", server="6001",
            createdAt="2026-12-03T16:10:00+08:00",
        )
        self.daemon.add_message(
            "nf2", room, "", type_=3, sender="wxid_alice", server="6002",
            createdAt="2026-12-03T16:11:00+08:00",
        )
        self.daemon.media["nf2"] = [{
            "id": "asset-nf2", "state": "available", "variant": "original",
            "actualVariant": "original", "contentType": "image/png", "byteLength": len(pic_png),
        }]
        self.daemon.media_bytes["asset-nf2"] = (pic_png, "image/png")

        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "nf1", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        tg_nf1 = self.b.bot.sent[-1]
        await self.b.handle_event({
            "cursor": "2", "kind": "message.committed",
            "data": {"messageId": "nf2", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        tg_nf2 = self.b.bot.sent[-1]

        # User sends a message from Telegram (-850) to WeChat (`sends` returns serverMessageId="901", localMessageId="local1")
        user_msg_ts = 1700001234
        self.daemon.add_message(
            "local1", room, "收到，我转给文件助手", type_=1, direction="outgoing",
            sender="wxid_self", server="901", createdAt="2026-12-03T16:12:00+08:00",
        )
        await self.b.on_tg_message(tg_event(-850, 700, "收到，我转给文件助手", date=user_msg_ts))

        # Prepare the combined 49/19 message that agent-wechat v4.0.0 commits in `filehelper`
        self.daemon.add_message(
            "local-comb-1",
            "filehelper",
            "[Chat History] 群聊的聊天记录\nAlice: 方案见下图\nAlice: [Image]\n我: 收到，我转给文件助手",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
            createdAt="2026-12-03T16:15:00+08:00",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {
                        "id": "0", "kind": "text", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-03T16:10:00+08:00", "text": "方案见下图",
                    },
                    {
                        "id": "1", "kind": "image", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-03T16:11:00+08:00",
                    },
                    {
                        "id": "2", "kind": "text", "senderName": "我", "senderId": "wxid_self",
                        "sentAt": "2026-12-03T16:12:00+08:00", "text": "收到，我转给文件助手",
                    },
                ],
            },
        )
        self.daemon.item_media[("local-comb-1", "1")] = [{
            "id": "asset-item-1", "itemId": "1", "kind": "image", "state": "pending",
            "variant": "original", "actualVariant": None, "contentType": "image/png",
            "advertisedByteLength": len(pic_png), "byteLength": len(pic_png),
        }]
        self.daemon.media_bytes["asset-item-1"] = (pic_png, "image/png")

        # Simulate Telethon firing `UpdateNewMessage` on `self.user` BEFORE `user.send_file` returns!
        async def _simulate_telethon_self_echo(sent_obj):
            raw_cap = sent_obj.kwargs.get("caption") or sent_obj.text or ""
            m_href = re.search(r'href="([^"]+)"', raw_cap)
            plain_cap = re.sub(r"<[^>]+>", "", raw_cap)
            ents = (
                [tl_types.MessageEntityTextUrl(offset=0, length=len(plain_cap), url=m_href.group(1))]
                if m_href else []
            )
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, plain_cap,
                date=sent_obj.date, media=sent_obj.media, media_uid=sent_obj._media_uid, entities=ents,
            ))

        self.b.user.on_send = _simulate_telethon_self_echo

        # 2) User natively multi-selects all 3 messages in Telegram and forwards them into filehelper (-851)!
        await self.b.on_tg_message(tg_event(
            -851, 801, tg_nf1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_nf1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -851, 802, tg_nf2.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=tg_nf2._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_nf2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        # Third message uses `hidden_user` (user has Telegram forward-privacy enabled)
        await self.b.on_tg_message(tg_event(
            -851, 803, "收到，我转给文件助手",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(user_msg_ts, tz=timezone.utc),
                from_name="Me",
            ),
        ))

        # Before debounce finishes, nothing sent yet; wait for debounce timer + card rendering to settle
        await self._wait_native_fwd_idle(-851, "filehelper")

        # Must invoke POST /forwards ONCE in `combine` mode with all 3 WeChat message IDs in order!
        self.assertEqual(len(self.daemon.forwards), 1)
        fbody, _ = self.daemon.forwards[0]
        self.assertEqual(fbody["destination"], "filehelper")
        self.assertEqual(fbody["mode"], "combine")
        self.assertEqual(fbody["sourceThreadId"], room)
        self.assertEqual(fbody["messageIds"], ["nf1", "nf2", "local1"])
        # No extra re-upload via POST /sends (only the earlier user send `local1` — self-echo was suppressed!)
        self.assertEqual(len(self.daemon.sends), 1)

        # Original bubbles are deleted BEFORE sending the replacement card, and the card belongs to `self.user`!
        self.assertEqual(self.b.user.deleted[-3:], [801, 802, 803])
        op_names = [op[0] for op in self.b.user.ops]
        self.assertIn("delete_messages", op_names)
        self.assertIn("send_file", op_names)
        self.assertLess(op_names.index("delete_messages"), op_names.index("send_file"))

        # Bot sent NOTHING in filehelper (-851); user sent the chat-history card with caption hyperlink!
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -851], [])
        fh_user_sent = [s for s in self.b.user.sent if s.chat == -851]
        self.assertEqual(len(fh_user_sent), 1)
        card = fh_user_sent[0]
        self.assertEqual(getattr(card.file, "name", ""), "chat-history-card.png")
        caption = card.kwargs.get("caption") or ""
        self.assertNotIn("我（转发）", caption)
        self.assertIsNone(card.kwargs.get("buttons"))
        self.assertIn("查看聊天记录（3 条）", caption)
        m_url = re.search(r'href="([^"]+)"', caption)
        self.assertIsNotNone(m_url)

        # Mini App serves inline image for nf2 & exact timestamps from saved history sources!
        hid = m_url.group(1).split("startapp=h_", 1)[1]
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()
        self.assertEqual(payload["items"][0]["timeText"], "16:10")
        self.assertEqual(payload["items"][1]["timeText"], "16:11")
        media_url = payload["items"][1]["mediaUrl"]
        self.assertTrue(media_url.startswith("/wxcall/history/"))
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{media_url}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), pic_png)

        # Late post-return `UpdateNewMessage` for the same card id is also suppressed
        await _simulate_telethon_self_echo(card)
        self.assertEqual(len(self.daemon.sends), 1)

        # SSE `local_send` echo AND `message.updated` for `local-comb-1` do NOT duplicate or overwrite via bot!
        await self.b.handle_event({
            "cursor": "99", "kind": "message.committed",
            "data": {"messageId": "local-comb-1", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        await self.b.handle_event({
            "cursor": "100", "kind": "message.updated",
            "data": {"messageId": "local-comb-1", "threadId": "filehelper"},
        })
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -851], [])
        self.assertEqual(len([s for s in self.b.user.sent if s.chat == -851]), 1)

        # Deleting the user-owned card recalls `local-comb-1` on WeChat
        await self.b.on_tg_delete(SimpleNamespace(chat_id=-851, deleted_ids=[card.id]))
        self.assertEqual(len(self.daemon.recalls), 1)
        self.assertEqual(self.daemon.recalls[0][0], "local-comb-1")

    async def test_native_tg_forward_single_separate_followup_flush_contact_card_and_external_fallback(self):
        """Test single native forward (`separate`, keeps bubble & suppresses echo), immediate flush when followed by
        typed text, contact-card guard falling back to `separate`, and external Telegram forward regular send."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_alice", -860, "Alice")
        self.b.store.link("wxid_bob", -861, "Bob")

        self.daemon.add_message("m_txt", "wxid_alice", "原消息内容", type_=1, server="7001")
        self.daemon.add_message(
            "m_card", "wxid_alice", "", type_=42, server="7002",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "赵六"},
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "m_txt", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_txt = self.b.bot.sent[-1]
        await self.b.handle_event({
            "cursor": "2", "kind": "message.committed",
            "data": {"messageId": "m_card", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_card = self.b.bot.sent[-1]

        # 1) Single native forward + immediate typed follow-up comment -> flushes forward BEFORE sending typed text!
        self.b._native_fwd_debounce = 5.0  # long debounce proves typed comment triggers immediate ordered flush
        await self.b.on_tg_message(tg_event(
            -861, 901, tg_txt.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_txt.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        self.assertEqual(len(self.daemon.forwards), 0)
        await self.b.on_tg_message(tg_event(-861, 902, "你看这条"))
        # Forward flushed first (separate mode), THEN "你看这条" sent via POST /sends!
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "separate")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["m_txt"])
        self.assertEqual(self.daemon.sends[-1][0]["text"], "你看这条")
        # Single separate forward keeps the user's bubble (not deleted) and suppresses SSE echo via add_sent
        self.assertNotIn(901, self.b.user.deleted)
        self.assertTrue(self.b.store.is_sent("wxid_bob", "960010"))

        # 2) Multi-select containing a contact card -> automatically switches to `separate` mode (never fails combine)
        self.b._native_fwd_debounce = 0.03
        await self.b.on_tg_message(tg_event(
            -861, 903, tg_txt.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_txt.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -861, 904, tg_card.message,
            media=tl_types.MessageMediaDocument() if tg_card._media_uid else None,
            media_uid=tg_card._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-861, "wxid_bob")
        self.assertEqual(len(self.daemon.forwards), 2)
        self.assertEqual(self.daemon.forwards[1][0]["mode"], "separate")
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["m_txt", "m_card"])

        # 3) External Telegram forward (unrelated Telegram user id=55555) -> immediately falls back to normal send
        sends_before = len(self.daemon.sends)
        await self.b.on_tg_message(tg_event(
            -861, 905, "/not_a_cmd external tg post",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(1700009999, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=55555),
            ),
        ))
        self.assertEqual(len(self.daemon.sends), sends_before + 1)
        self.assertEqual(self.daemon.sends[-1][0]["text"], "/not_a_cmd external tg post")
        self.assertEqual(len(self.daemon.forwards), 2)

    async def test_botapi_forward_origin_and_bot_only_native_combine_and_404_fallback(self):
        """Verify Bot API `BotIncomingMessage` / `BotSentMessage` forward_origin + file_unique_id parsing,
        bot-only native multi-forward combine + bubble cleanup, and 404 fallback for pre-3.9.0 daemons."""
        from bridge.botapi import BotApiClient, BotMessageEvent, BotSentMessage

        bot_api = BotApiClient("123:tok")
        sent_photo = BotSentMessage({
            "message_id": 50,
            "date": 1733220000,
            "chat": {"id": -1009001},
            "caption": "合同扫描件",
            "photo": [{"file_id": "f1", "file_unique_id": "UQ_CONTRACT", "width": 100, "height": 100}],
        })
        self.assertEqual(sent_photo.date, 1733220000)
        self.assertEqual(sent_photo._media_uid, "uid:UQ_CONTRACT")

        ev_fwd_user = BotMessageEvent(bot_api, {
            "message_id": 60,
            "date": 1733220100,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "caption": "合同扫描件",
            "photo": [{"file_id": "f2", "file_unique_id": "UQ_CONTRACT", "width": 100, "height": 100}],
            "forward_origin": {
                "type": "user",
                "date": 1733220000,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })
        self.assertEqual(ev_fwd_user.message.fwd_from.origin_type, "user")
        self.assertEqual(ev_fwd_user.message.fwd_from.from_user_id, 777)
        self.assertEqual(ev_fwd_user.message.fwd_from.date, 1733220000)
        self.assertEqual(ev_fwd_user.message._media_uid, "uid:UQ_CONTRACT")

        # Wire into bot-only bridge and forward 2 messages via Bot API events
        self.b.bot_only = True
        self.b.user = None
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -1009001, "Alice")
        self.b.store.link("filehelper", -1009002, "文件传输助手")
        self.daemon.add_message("b1", "wxid_alice", "请查收合同", type_=1, server="8001")
        self.daemon.add_message("b2", "wxid_alice", "", type_=3, server="8002")

        self.b._index_tg_fwd_msg(-1009001, "bot", BotSentMessage({
            "message_id": 49, "date": 1733219999, "chat": {"id": -1009001}, "text": "请查收合同",
        }), "wxid_alice", "b1", "8001", sender_kind="bot")
        self.b._index_tg_fwd_msg(-1009001, "bot", sent_photo, "wxid_alice", "b2", "8002", sender_kind="bot")

        self.daemon.add_message(
            "local-comb-1", "filehelper", "[Chat History] Alice的聊天记录\nAlice: 请查收合同\nAlice: [media]",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
        )

        ev_fwd_text = BotMessageEvent(bot_api, {
            "message_id": 59,
            "date": 1733220099,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "text": "请查收合同",
            "forward_origin": {
                "type": "user",
                "date": 1733219999,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })

        await self.b.on_tg_message(ev_fwd_text)
        await self.b.on_tg_message(ev_fwd_user)
        await self._wait_native_fwd_idle(-1009002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["b1", "b2"])
        self.assertIn(59, self.b.bot.deleted)
        self.assertIn(60, self.b.bot.deleted)
        fh_cards = [s for s in self.b.bot.sent if s.chat == -1009002]
        self.assertEqual(len(fh_cards), 1)
        self.assertEqual(getattr(fh_cards[0].file, "name", ""), "chat-history-card.png")

        # Pre-3.9.0 daemon returning 404 on POST /forwards falls back seamlessly to regular send without deleting bubble
        self.daemon.forward_error = (404, "not_found")
        sends_before = len(self.daemon.sends)
        ev_fwd_404 = BotMessageEvent(bot_api, {
            "message_id": 61,
            "date": 1733220200,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "text": "请查收合同",
            "forward_origin": {
                "type": "user",
                "date": 1733219999,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })
        await self.b.on_tg_message(ev_fwd_404)
        await self._wait_native_fwd_idle(-1009002, "filehelper")
        self.assertEqual(len(self.daemon.sends), sends_before + 1)
        self.assertEqual(self.daemon.sends[-1][0]["text"], "请查收合同")
        self.assertNotIn(61, self.b.bot.deleted)
        await bot_api.disconnect()

    async def test_native_tg_forward_single_history_card_user_owned_chained_and_disambiguates_text(self):
        """Forwarding a single 49/19 chat-history card natively replaces it with a user-owned card + Mini App link,
        which can itself be natively forwarded onward; identical text at the same second is disambiguated by siblings."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_charlie", "Charlie")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -870, "Alice")
        self.b.store.link("wxid_charlie", -871, "Charlie")
        self.b.store.link("filehelper", -872, "文件传输助手")

        # 1) Single 49/19 chat-history card natively forwarded to filehelper becomes a user-owned card + caption link
        hist_ch = {
            "title": "讨论记录",
            "truncated": False,
            "items": [
                {"id": "0", "kind": "text", "senderName": "Alice", "text": "第一点"},
                {"id": "1", "kind": "text", "senderName": "Bob", "text": "第二点"},
            ],
        }
        self.daemon.add_message(
            "m_hist_orig", "wxid_alice",
            "[Chat History] 讨论记录\nAlice: 第一点\nBob: 第二点",
            type_=49, appMessageType=19, sender="wxid_alice", server="8101",
            chatHistory=hist_ch,
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "m_hist_orig", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_hist_card = self.b.bot.sent[-1]
        self.daemon.add_message(
            "local-fwd-1-0", "filehelper",
            "[Chat History] 讨论记录\nAlice: 第一点\nBob: 第二点",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="960010",
            chatHistory=hist_ch,
        )
        await self.b.on_tg_message(tg_event(
            -872, 950, tg_hist_card.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=tg_hist_card._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_hist_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-872, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "separate")
        self.assertIn(950, self.b.user.deleted)
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -872], [])
        fh_card = [s for s in self.b.user.sent if s.chat == -872][-1]
        self.assertEqual(getattr(fh_card.file, "name", ""), "chat-history-card.png")
        self.assertIn("查看聊天记录（2 条）", fh_card.kwargs.get("caption") or "")
        self.assertIn("startapp=h_", fh_card.kwargs.get("caption") or "")

        # Chained forward: natively forwarding that user-owned card to Charlie resolves via sender_kind='user'!
        self.daemon.add_message(
            "local-fwd-2-0", "wxid_charlie",
            "[Chat History] 讨论记录\nAlice: 第一点\nBob: 第二点",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="960020",
            chatHistory=hist_ch,
        )
        await self.b.on_tg_message(tg_event(
            -871, 955, fh_card.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=fh_card._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(fh_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=999),
            ),
        ))
        await self._wait_native_fwd_idle(-871, "wxid_charlie")
        self.assertEqual(len(self.daemon.forwards), 2)
        self.assertEqual(self.daemon.forwards[1][0]["sourceThreadId"], "filehelper")
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["local-fwd-1-0"])
        self.assertEqual(len([s for s in self.b.user.sent if s.chat == -871]), 1)

        # 2) Same text "收到" sent at identical timestamp in Alice & Charlie -> disambiguated by Alice sibling!
        same_ts = 1733229999
        self.daemon.add_message("m_dup_a", "wxid_alice", "收到", type_=1, server="8201")
        self.daemon.add_message("m_dup_c", "wxid_charlie", "收到", type_=1, server="8202")
        self.daemon.add_message("m_uniq_a", "wxid_alice", "周三下午三点开会", type_=1, server="8203")
        from bridge.forwards import _normalize_fwd_text_hash
        self.b.store.index_tg_forward(
            -870, "bot", 301, tg_date=same_ts, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("收到"), wx_thread="wxid_alice", wx_msg="m_dup_a", wx_server="8201",
        )
        self.b.store.index_tg_forward(
            -871, "bot", 302, tg_date=same_ts, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("收到"), wx_thread="wxid_charlie", wx_msg="m_dup_c", wx_server="8202",
        )
        self.b.store.index_tg_forward(
            -870, "bot", 303, tg_date=same_ts + 1, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("周三下午三点开会"), wx_thread="wxid_alice", wx_msg="m_uniq_a", wx_server="8203",
        )
        self.daemon.add_message(
            "local-comb-2", "filehelper",
            "[Chat History] Alice的聊天记录\nAlice: 收到\nAlice: 周三下午三点开会",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95002",
        )
        await self.b.on_tg_message(tg_event(
            -872, 951, "收到",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(same_ts, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -872, 952, "周三下午三点开会",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(same_ts + 1, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-872, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 3)
        self.assertEqual(self.daemon.forwards[2][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[2][0]["messageIds"], ["m_dup_a", "m_uniq_a"])

    async def test_user_owned_combine_card_text_fallbacks_and_immediate_render_without_wx_body(self):
        """Verify user-owned combine forwarding when (a) WeChat hasn't indexed the created 49/19 message yet,
        (b) link_card_images=False falls back to user-sent compact HTML + link, and (c) call_web=None falls
        back to user-sent expandable blockquote chunks."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        # (a) wx.message(loc) returns 404 & forward_outgoing=False -> still renders immediately as user-owned card
        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="app",
            forward_outgoing=False,
        )
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -880, "Alice")
        self.b.store.link("filehelper", -881, "文件传输助手")
        self.daemon.add_message("u1", "wxid_alice", "第一条", type_=1, server="8301")
        self.daemon.add_message("u2", "wxid_alice", "第二条", type_=1, server="8302")
        for cur, mid in (("1", "u1"), ("2", "u2")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        t1, t2 = self.b.bot.sent[-2], self.b.bot.sent[-1]

        await self.b.on_tg_message(tg_event(
            -881, 961, t1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -881, 962, t2.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-881, "filehelper")
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -881], [])
        user_cards = [s for s in self.b.user.sent if s.chat == -881]
        self.assertEqual(len(user_cards), 1)
        self.assertEqual(getattr(user_cards[0].file, "name", ""), "chat-history-card.png")
        self.assertIn("查看聊天记录（2 条）", user_cards[0].kwargs.get("caption") or "")

        # (b) link_card_images=False -> user sends compact HTML + clickable hyperlink (never bot)
        self.b.cfg.bridge.link_card_images = False
        await self.b.on_tg_message(tg_event(
            -881, 963, t1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -881, 964, t2.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-881, "filehelper")
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -881], [])
        compact_msg = self.b.user.sent[-1]
        self.assertIsNone(compact_msg.file)
        self.assertIn("startapp=h_", compact_msg.text or "")
        self.assertIn("第一条", compact_msg.text or "")
        self.assertIs(compact_msg.kwargs.get("link_preview"), False)

        # (c) call_web=None -> user sends expandable blockquote chunks (never bot)
        self.b.web_app = None
        await self.b.on_tg_message(tg_event(
            -881, 965, t1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -881, 966, t2.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-881, "filehelper")
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -881], [])
        quote_msg = self.b.user.sent[-1]
        self.assertIsNone(quote_msg.file)
        self.assertIn("<blockquote expandable>", quote_msg.text or "")
        self.assertIn("第一条", quote_msg.text or "")
        self.assertIn("第二条", quote_msg.text or "")

    async def test_history_viewer_official_wechat_dates_multiday_crossyear_recovery_and_ui(self):
        """Sync chat-history viewer timestamps, local source recovery, remark labels, and UI structure with official WeChat:
        - Same-day: header `YYYY年M月D日`, per-item `HH:MM` (even when forwarded days later from phone WeChat).
        - Multi-day (same year): header `YYYY年M月D日 至 YYYY年M月D日`, per-item `M月D日 HH:MM`, no dateHeader dividers.
        - Multi-day (cross year): header `YYYY年M月D日 至 YYYY年M月D日`, per-item `YYYY年M月D日 HH:MM`.
        - Remark display: `nickname (remark)` when contact has distinct remark.
        """
        self.daemon.add_thread("wxid_demo_chen", "陈示例", kind="direct")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact(
            "wxid_demo_chen", "陈示例", remark="陈示例", nickname="星河·示例号", relation="friend",
        )
        self.b.store.link("filehelper", -890, "文件传输助手")
        good_init = _make_init_data(self.bot_token, 999)

        # 1) Phone-forwarded 49/19 on Dec 3 containing 4 messages from Nov 30 18:23 via v4.0.0 chatHistory
        self.daemon.add_message(
            "m_phone_same_day",
            "filehelper",
            "[Chat History] 演示账号小七和星河·示例号的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="9101",
            createdAt="2026-12-03T18:59:00+08:00",
            chatHistory={
                "title": "演示账号小七和星河·示例号的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "演示账号小七", "senderId": "wxid_self",
                     "sentAt": "2026-11-30T18:23:00+08:00", "text": "刚看到这条"},
                    {"id": "1", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAt": "2026-11-30T18:23:10+08:00", "text": "系统自动推的"},
                    {"id": "2", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAtText": "2026-11-30 18:23", "text": "我也不太清楚"},
                    {"id": "3", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAt": "2026-11-30T18:23:30+08:00", "text": "顺手转过来了"},
                ],
            },
        )
        hid_same = self.b.store.history_id("m_phone_same_day", "filehelper", "9101")
        async with self.http.post(f"{self.base}/history/{hid_same}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_same = await resp.json()
        self.assertEqual(p_same["dateText"], "2026年11月30日")
        self.assertEqual([it["timeText"] for it in p_same["items"]], ["18:23", "18:23", "18:23", "18:23"])
        self.assertEqual(p_same["items"][0]["sender"], "演示账号小七")
        self.assertEqual(p_same["items"][1]["sender"], "星河·示例号 (陈示例)")
        self.assertTrue(all("dateHeader" not in it for it in p_same["items"]))

        # 2) Multi-day (same year): Nov 30 -> Dec 3
        self.daemon.add_message(
            "m_multiday",
            "filehelper",
            "[Chat History] 演示账号小七和星河·示例号的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="9102",
            createdAt="2026-12-03T19:00:00+08:00",
            chatHistory={
                "title": "演示账号小七和星河·示例号的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "演示账号小七", "senderId": "wxid_self",
                     "sentAt": "2026-11-30T18:23:00+08:00", "text": "周末一起去爬山吗"},
                    {"id": "1", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAt": "2026-11-30T18:25:00+08:00", "text": "这周安排满了"},
                    {"id": "2", "kind": "text", "senderName": "演示账号小七", "senderId": "wxid_self",
                     "sentAt": "2026-12-03T13:19:00+08:00", "text": "你们平时也这么早起吗?"},
                    {"id": "3", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAt": "2026-12-03T13:20:00+08:00", "text": "这一版文档草稿改完了，正在完善大纲"},
                ],
            },
        )
        hid_multi = self.b.store.history_id("m_multiday", "filehelper", "9102")
        async with self.http.post(f"{self.base}/history/{hid_multi}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_multi = await resp.json()
        self.assertEqual(p_multi["dateText"], "2026年11月30日 至 2026年12月3日")
        self.assertEqual(
            [it["timeText"] for it in p_multi["items"]],
            ["11月30日 18:23", "11月30日 18:25", "12月3日 13:19", "12月3日 13:20"],
        )
        self.assertTrue(all("dateHeader" not in it for it in p_multi["items"]))

        # 3) Multi-day (cross year): 2025-12-31 -> 2026-01-01
        self.daemon.add_message(
            "m_crossyear",
            "filehelper",
            "[Chat History] 跨年记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="9103",
            createdAt="2026-01-02T10:00:00+08:00",
            chatHistory={
                "title": "跨年记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "演示账号小七", "senderId": "wxid_self",
                     "sentAt": "2025-12-31T23:55:00+08:00", "text": "新年快乐"},
                    {"id": "1", "kind": "text", "senderName": "星河·示例号", "senderId": "wxid_demo_chen",
                     "sentAt": "2026-01-01T00:05:00+08:00", "text": "同乐"},
                ],
            },
        )
        hid_year = self.b.store.history_id("m_crossyear", "filehelper", "9103")
        async with self.http.post(f"{self.base}/history/{hid_year}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_year = await resp.json()
        self.assertEqual(p_year["dateText"], "2025年12月31日 至 2026年1月1日")
        self.assertEqual(
            [it["timeText"] for it in p_year["items"]],
            ["2025年12月31日 23:55", "2026年1月1日 00:05"],
        )

        # 4) Verify served history.html uses official WeChat per-row layout, no `共 N 条` header suffix, and dot footer
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=h_{hid_same}") as resp:
            self.assertEqual(resp.status, 200)
            html_page = await resp.text()
        self.assertIn("msg-row", html_page)
        self.assertIn("foot-dot", html_page)
        self.assertNotIn("'共 ' + items.length + ' 条'", html_page)

    async def test_user_owned_combine_card_uses_bot_inline_mode_supports_chained_forward_and_falls_back(self):
        from datetime import datetime, timezone
        from telethon import errors, types as tl_types

        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="app",
            forward_outgoing=False,
        )
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_charlie", "Charlie")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -890, "Alice")
        self.b.store.link("filehelper", -891, "文件传输助手")
        self.b.store.link("wxid_charlie", -892, "Charlie")
        self.daemon.add_message("h1", "wxid_alice", "第一条", type_=1, server="8401")
        self.daemon.add_message("h2", "wxid_alice", "第二条", type_=1, server="8402")
        for cur, mid in (("1", "h1"), ("2", "h2")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        t1, t2 = self.b.bot.sent[-2], self.b.bot.sent[-1]

        # Wire real inline handler between FakeUser and FakeBot
        self.b.bot.inline_handler = self.b.on_bot_inline_query
        self.b.user.inline_bot = self.b.bot
        self.b.user.inline_sender_id = self.b.owner_id

        async def echo_user_send(sent_obj):
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, sent_obj.message,
                media=sent_obj.media, media_uid=sent_obj._media_uid,
                via_bot_id=sent_obj.via_bot_id,
            ))
        self.b.user.on_send = echo_user_send

        # 1) Multi-select combine forward -> uploads chat-history-card.png and sends via inline mode with URL button
        self.b.user.ops.clear()
        for msg_id, src in ((971, t1), (972, t2)):
            await self.b.on_tg_message(tg_event(
                -891, msg_id, src.message,
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(src.date, tz=timezone.utc),
                    from_id=tl_types.PeerUser(user_id=777),
                ),
            ))
        await self._wait_native_fwd_idle(-891, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual([s for s in self.b.bot.sent if s.chat == -891], [])
        self.assertEqual(self.b.bot.uploaded_files[-1][1], "chat-history-card.png")
        self.assertEqual(self.b.bot.inline_events[-1].answered[-1]["cache_time"], 0)
        self.assertTrue(self.b.bot.inline_events[-1].answered[-1]["private"])
        inline_card = self.b.user.inline_sent[-1]
        self.assertEqual(inline_card.chat, -891)
        self.assertEqual(inline_card.via_bot_id, 777)
        self.assertEqual(inline_card.file.name, "chat-history-card.png")
        self.assertEqual(inline_card.kwargs.get("caption"), "")
        btn0 = inline_card.reply_markup.rows[0].buttons[0]
        self.assertEqual(btn0.text, "📜 查看聊天记录（2 条）")
        self.assertIn("startapp=h_", btn0.type.url)
        self.assertIsNotNone(self.b.store.wx_for_tg(-891, inline_card.id))

        # 2) Chained native forward of that via-@bot inline card (Telegram keeps via_bot_id=777 on forwarded copy!)
        self.daemon.add_message(
            "local-comb-1", "filehelper", "[Chat History] Alice的聊天记录\nAlice: 第一条\nAlice: 第二条",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="96001",
            chatHistory={
                "title": "Alice的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "Alice", "text": "第一条"},
                    {"id": "1", "kind": "text", "senderName": "Alice", "text": "第二条"},
                ],
            },
        )
        await self.b.on_tg_message(tg_event(
            -892, 973, inline_card.message,
            media=inline_card.media,
            media_uid=inline_card._media_uid,
            via_bot_id=777,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(inline_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=self.b.owner_id),
            ),
        ))
        await self._wait_native_fwd_idle(-892, "wxid_charlie")
        self.assertEqual(len(self.daemon.forwards), 2)
        self.assertEqual(self.daemon.forwards[1][0]["mode"], "separate")
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["local-comb-1"])
        chained_card = self.b.user.inline_sent[-1]
        self.assertEqual(chained_card.chat, -892)
        self.assertEqual(chained_card.reply_markup.rows[0].buttons[0].text, "📜 查看聊天记录（2 条）")

        # 3) Forwarding an unrelated third-party inline bot message (via_bot_id != our bot) is still ignored
        sends_before = len(self.daemon.sends)
        await self.b.on_tg_message(tg_event(
            -892, 974, "third-party inline",
            via_bot_id=888,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(inline_card.date + 10, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=self.b.owner_id),
            ),
        ))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertEqual(len(self.daemon.forwards), 2)

        # 4) Text-only mode (`link_card_images = False`) -> sends inline article with URL button
        self.b.cfg.bridge.link_card_images = False
        try:
            for msg_id, src in ((975, t1), (976, t2)):
                await self.b.on_tg_message(tg_event(
                    -891, msg_id, src.message,
                    fwd_from=tl_types.MessageFwdHeader(
                        date=datetime.fromtimestamp(src.date, tz=timezone.utc),
                        from_id=tl_types.PeerUser(user_id=777),
                    ),
                ))
            await self._wait_native_fwd_idle(-891, "filehelper")
            text_inline = self.b.user.inline_sent[-1]
            self.assertIsNone(text_inline.file)
            self.assertIn("第一条", text_inline.text)
            self.assertEqual(text_inline.reply_markup.rows[0].buttons[0].text, "📜 查看聊天记录（2 条）")
            self.assertIn("startapp=h_", text_inline.reply_markup.rows[0].buttons[0].type.url)
        finally:
            self.b.cfg.bridge.link_card_images = True

        # 5) BotInlineDisabledError -> falls back cleanly to direct send_file with caption link
        self.b.user.inline_error = errors.BotInlineDisabledError(request=None)
        try:
            for msg_id, src in ((977, t1), (978, t2)):
                await self.b.on_tg_message(tg_event(
                    -891, msg_id, src.message,
                    fwd_from=tl_types.MessageFwdHeader(
                        date=datetime.fromtimestamp(src.date, tz=timezone.utc),
                        from_id=tl_types.PeerUser(user_id=777),
                    ),
                ))
            await self._wait_native_fwd_idle(-891, "filehelper")
        finally:
            self.b.user.inline_error = None
        fb_card = self.b.user.sent[-1]
        self.assertIsNone(fb_card.via_bot_id)
        self.assertEqual(fb_card.file.name, "chat-history-card.png")
        self.assertIn("查看聊天记录（2 条）", fb_card.kwargs.get("caption") or "")

    async def test_combine_forward_passes_official_chinese_title_for_direct_and_group_chats(self):
        from datetime import datetime, timezone
        from telethon import types as tl_types

        await self.make_bridge(
            web_app_url="http://127.0.0.1/wxcall",
            web_app_listen="127.0.0.1:0",
            web_app_name="app",
            forward_outgoing=False,
        )
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact(
            "wxid_demo_chen", "陈示例", nickname="星河·示例号", remark="陈示例", relation="friend",
        )
        self.daemon.add_thread("wxid_demo_chen", "陈示例", kind="direct")
        self.daemon.add_thread("12345@chatroom", "开发群", kind="group")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_demo_chen", -895, "陈示例")
        self.b.store.link("12345@chatroom", -896, "👥 开发群")
        self.b.store.link("filehelper", -897, "文件传输助手")

        self.daemon.add_message("d1", "wxid_demo_chen", "?", type_=1, direction="outgoing", sender="wxid_self", server="8501")
        self.daemon.add_message("d2", "wxid_demo_chen", "你这安排挺惬意啊?", type_=1, direction="incoming", sender="wxid_demo_chen", server="8502")
        self.daemon.add_message("g1", "12345@chatroom", "群消息1", type_=1, sender="wxid_demo_chen", server="8503")
        self.daemon.add_message("g2", "12345@chatroom", "群消息2", type_=1, sender="wxid_demo_chen", server="8504")
        # Record d1 as user-sent and forward d2/g1/g2 as bot-sent so native forward resolves all of them
        self.b.store.map_message(-895, "user", 501, "wxid_demo_chen", "d1", "8501")
        self.b._index_tg_fwd_msg(
            -895, "user", SimpleNamespace(id=501, date=1700001001, message="?", media=None),
            "wxid_demo_chen", "d1", "8501", sender_kind="user",
        )
        for cur, mid, tid in (("1", "d2", "wxid_demo_chen"), ("2", "g1", "12345@chatroom"), ("3", "g2", "12345@chatroom")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": tid, "origin": "live", "direction": "incoming"},
            })
        tg_d2, tg_g1, tg_g2 = self.b.bot.sent[-3], self.b.bot.sent[-2], self.b.bot.sent[-1]

        # Even if daemon echoes an English default title on wx.message("local-comb-1"),
        # our request passes the Chinese title AND the rendered card uses the Chinese title.
        self.daemon.add_message(
            "local-comb-1", "filehelper",
            "[Chat History] Chat History for 演示账号小七 and 星河·示例号\n演示账号小七: ?\n星河·示例号: 你这安排挺惬意啊?",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="96001",
        )
        with mock.patch("bridge.cards.render_chat_history_card", return_value=_png(800, 260, (255, 255, 255))) as card_mock:
            # 1) Direct chat combine -> "{self_nick}和{peer_nick}的聊天记录" (uses nicknames, not remark)
            await self.b.on_tg_message(tg_event(
                -897, 981, "?",
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(1700001001, tz=timezone.utc),
                    from_id=tl_types.PeerUser(user_id=self.b.owner_id),
                ),
            ))
            await self.b.on_tg_message(tg_event(
                -897, 982, tg_d2.message,
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(tg_d2.date, tz=timezone.utc),
                    from_id=tl_types.PeerUser(user_id=777),
                ),
            ))
            await self._wait_native_fwd_idle(-897, "filehelper")
            self.assertEqual(self.daemon.forwards[-1][0].get("title"), "演示账号小七和星河·示例号的聊天记录")
            self.assertEqual(card_mock.call_args.kwargs["title"], "演示账号小七和星河·示例号的聊天记录")

            # 2) Group chat combine -> "群聊的聊天记录"
            for msg_id, src in ((983, tg_g1), (984, tg_g2)):
                await self.b.on_tg_message(tg_event(
                    -897, msg_id, src.message,
                    fwd_from=tl_types.MessageFwdHeader(
                        date=datetime.fromtimestamp(src.date, tz=timezone.utc),
                        from_id=tl_types.PeerUser(user_id=777),
                    ),
                ))
            await self._wait_native_fwd_idle(-897, "filehelper")
            self.assertEqual(self.daemon.forwards[-1][0].get("title"), "群聊的聊天记录")
            self.assertEqual(card_mock.call_args.kwargs["title"], "群聊的聊天记录")

    async def test_fetch_avatar_passes_room_id_only_for_openim_and_falls_back_on_legacy_400(self):
        # OpenIM member with group context sends {"roomId": ...}
        self.daemon.avatar_require_room["10001@openim"] = {"12345@im.chatroom"}
        data, why = await self.b.wx.fetch_avatar("10001@openim", room_id="12345@im.chatroom", retry_delays=(0,))
        self.assertEqual(data, AVATAR)
        self.assertEqual(why, "")
        self.assertEqual(self.daemon.avatar_refresh_requests[-1], ("10001@openim", {"roomId": "12345@im.chatroom"}))

        # Ordinary WeChat ID and @kefu.openim never attach roomId
        data_wx, _ = await self.b.wx.fetch_avatar("wxid_alice", room_id="12345@chatroom", retry_delays=(0,))
        self.assertEqual(data_wx, AVATAR)
        self.assertEqual(self.daemon.avatar_refresh_requests[-1], ("wxid_alice", {}))

        data_kf, _ = await self.b.wx.fetch_avatar("kf_1@kefu.openim", room_id="12345@im.chatroom", retry_delays=(0,))
        self.assertEqual(data_kf, AVATAR)
        self.assertEqual(self.daemon.avatar_refresh_requests[-1], ("kf_1@kefu.openim", {}))

        # Older agent-wechat returning 400 on {"roomId": ...} falls back cleanly to {}
        self.daemon.avatar_reject_room_id = True
        try:
            data_old, why_old = await self.b.wx.fetch_avatar(
                "99901@openim", room_id="12345@chatroom", retry_delays=(0,),
            )
            self.assertEqual(data_old, AVATAR)
            self.assertEqual(why_old, "")
            self.assertEqual(self.daemon.avatar_refresh_requests[-1], ("99901@openim", {}))
        finally:
            self.daemon.avatar_reject_room_id = False

    async def test_history_viewer_fetches_openim_avatars_with_room_context_across_group_and_cross_chat_forwards(self):
        import re
        from datetime import datetime, timezone
        from telethon import types as tl_types

        good_init = _make_init_data(self.bot_token, 999)
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("filehelper", -910, "文件传输助手")

        # --- Case A: Incoming 49/19 inside a WeCom external group (@im.chatroom) ---
        room_a = "10001@im.chatroom"
        uid_a = "10001@openim"
        self.daemon.add_thread(room_a, "外部项目群", kind="group")
        self.b.store.link(room_a, -911, "👥 外部项目群")
        self.daemon.group_members[room_a] = [
            {"id": uid_a, "displayName": "企微同事小张", "nickname": "企微同事小张"},
            {"id": "wxid_self", "displayName": "演示账号小七"},
        ]
        self.daemon.avatar_require_room[uid_a] = {room_a}
        self.daemon.add_message(
            "m_oi_a",
            room_a,
            "[Chat History] 群聊的聊天记录",
            type_=49,
            appMessageType=19,
            sender=uid_a,
            server="91001",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "企微同事小张", "text": "附件已发邮件"},
                    {"id": "1", "kind": "text", "senderName": "演示账号小七", "text": "收到"},
                ],
            },
        )
        hid_a = self.b.store.history_id("m_oi_a", room_a, "91001")
        async with self.http.post(f"{self.base}/history/{hid_a}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_a = await resp.json()
        self.assertEqual(p_a["items"][0]["senderId"], uid_a)
        av_a = p_a["items"][0]["avatarUrl"]
        self.assertTrue(av_a)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{av_a}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)
        self.assertIn((uid_a, {"roomId": room_a}), self.daemon.avatar_refresh_requests)

        # --- Case B: Native Telegram multi-select combine forward from @im.chatroom to filehelper ---
        room_b = "10002@im.chatroom"
        uid_b = "10002@openim"
        self.daemon.add_thread(room_b, "供应商群", kind="group")
        self.b.store.link(room_b, -912, "👥 供应商群")
        self.daemon.group_members[room_b] = [
            {"id": uid_b, "displayName": "王经理", "nickname": "王经理"},
            {"id": "wxid_self", "displayName": "演示账号小七"},
        ]
        self.daemon.avatar_require_room[uid_b] = {room_b}
        self.daemon.add_message(
            "oi_b1", room_b, "报价单已更新", type_=1, sender=uid_b, server="92001",
            createdAt="2026-12-03T10:00:00+08:00",
        )
        self.daemon.add_message(
            "oi_b2", room_b, "请确认价格", type_=1, sender=uid_b, server="92002",
            createdAt="2026-12-03T10:01:00+08:00",
        )
        for cur, mid in (("11", "oi_b1"), ("12", "oi_b2")):
            await self.b.handle_event({
                "cursor": cur, "kind": "message.committed",
                "data": {"messageId": mid, "threadId": room_b, "origin": "live", "direction": "incoming"},
            })
        tg_b1, tg_b2 = self.b.bot.sent[-2], self.b.bot.sent[-1]
        self.daemon.add_message(
            "local-comb-1", "filehelper",
            "[Chat History] 群聊的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "王经理", "senderId": uid_b, "text": "报价单已更新"},
                    {"id": "1", "kind": "text", "senderName": "王经理", "senderId": uid_b, "text": "请确认价格"},
                ],
            },
        )
        for mid_tg, src_tg in ((1101, tg_b1), (1102, tg_b2)):
            await self.b.on_tg_message(tg_event(
                -910, mid_tg, src_tg.message,
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(src_tg.date, tz=timezone.utc),
                    from_id=tl_types.PeerUser(user_id=777),
                ),
            ))
        await self._wait_native_fwd_idle(-910, "filehelper")
        user_card = self.b.user.sent[-1]
        m_url = re.search(r'startapp=h_([A-Za-z0-9]+)', user_card.kwargs.get("caption") or "")
        self.assertIsNotNone(m_url)
        hid_b = m_url.group(1)
        saved_b = self.b.store.get_history(hid_b)
        self.assertEqual(saved_b["sources"][0]["threadId"], room_b)
        async with self.http.post(f"{self.base}/history/{hid_b}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_b = await resp.json()
        self.assertEqual(p_b["items"][0]["senderId"], uid_b)
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{p_b['items'][0]['avatarUrl']}"
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)
        self.assertIn((uid_b, {"roomId": room_b}), self.daemon.avatar_refresh_requests)

        # --- Case C: Phone-forwarded 49/19 to filehelper with @Company suffix, roomDisplayName, & non-contact.db OpenIM ---
        room_c1 = "10003@chatroom"
        room_c2 = "10004@im.chatroom"
        uid_c1 = "10003@openim"  # only in room_c1 roster with roomDisplayName, missing from contact.db
        uid_c2 = "10004@openim"  # shares nickname "小王" with ordinary wxid_wang; 49/19 has "小王@腾讯科技"
        uid_c3 = "10005@openim"  # direct OpenIM thread missing from contact.db
        self.daemon.add_thread(room_c1, "示例跟单群", kind="group")
        self.daemon.add_thread(room_c2, "销售对接群", kind="group")
        self.daemon.add_thread(uid_c3, "企微客服小陈", kind="direct")
        self.daemon.missing_contacts.update({uid_c1, uid_c3})
        self.daemon.add_contact("wxid_wang", "小王", nickname="小王", relation="friend")
        self.daemon.add_contact(
            uid_c2, "小王", nickname="小王", relation="non_contact",
            classification={"category": "openim", "openIm": {"wordings": [{"languageId": 1, "text": "腾讯科技"}]}},
        )
        self.daemon.group_members[room_c1] = [
            {"id": uid_c1, "displayName": "示例对接-小吴", "roomDisplayName": "示例对接-小吴", "nickname": "小吴"},
        ]
        self.daemon.group_members[room_c2] = [
            {"id": uid_c2, "displayName": "小王", "nickname": "小王"},
        ]
        self.daemon.avatar_require_room[uid_c1] = {room_c1}
        self.daemon.avatar_require_room[uid_c2] = {room_c2}

        self.daemon.add_message(
            "m_oi_c",
            "filehelper",
            "[Chat History] 群聊的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="93001",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "示例对接-小吴", "text": "这份材料周五发"},
                    {"id": "1", "kind": "text", "senderName": "小王@腾讯科技", "text": "合同已签"},
                    {"id": "2", "kind": "text", "senderName": "企微客服小陈", "text": "已为您登记"},
                ],
            },
        )
        hid_c = self.b.store.history_id("m_oi_c", "filehelper", "93001")
        async with self.http.post(f"{self.base}/history/{hid_c}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_c = await resp.json()
        self.assertEqual([it["senderId"] for it in p_c["items"]], [uid_c1, uid_c2, uid_c3])
        for it in p_c["items"]:
            self.assertTrue(it["avatarUrl"])
            async with self.http.get(
                f"http://127.0.0.1:{self.b.web_app.bound_port}{it['avatarUrl']}"
            ) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.read(), AVATAR)
        self.assertIn((uid_c1, {"roomId": room_c1}), self.daemon.avatar_refresh_requests)
        self.assertIn((uid_c2, {"roomId": room_c2}), self.daemon.avatar_refresh_requests)
        self.assertIn((uid_c3, {}), self.daemon.avatar_refresh_requests)

        # --- Case D: Legacy sources without threadId + cross-group forward where wx_thread doesn't contain OpenIM user ---
        room_d_legacy = "10005@im.chatroom"
        uid_d_legacy = "10006@openim"
        self.daemon.add_thread(room_d_legacy, "历史旧群", kind="group")
        self.daemon.add_message("orig_m7", room_d_legacy, "旧记录消息", type_=1, sender=uid_d_legacy, server="94001")
        self.daemon.avatar_require_room[uid_d_legacy] = {room_d_legacy}
        self.daemon.add_message(
            "m_oi_d_legacy", "filehelper",
            "[Chat History] 群聊的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="94002",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "旧群企微", "senderId": uid_d_legacy, "text": "旧记录消息"},
                ],
            },
        )
        hid_d_legacy = self.b.store.save_history_sources(
            "filehelper",
            wx_msg="m_oi_d_legacy",
            wx_server="94002",
            sources=[{"id": "orig_m7", "senderId": uid_d_legacy, "senderName": "旧群企微", "createdAt": "2026-12-02T09:00:00+08:00"}],
        )
        async with self.http.post(f"{self.base}/history/{hid_d_legacy}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_d1 = await resp.json()
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{p_d1['items'][0]['avatarUrl']}"
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)
        self.assertIn((uid_d_legacy, {"roomId": room_d_legacy}), self.daemon.avatar_refresh_requests)

        room_d_other = "10006@chatroom"
        room_d_real = "10007@im.chatroom"
        uid_d_cross = "10007@openim"
        self.daemon.add_thread(room_d_other, "无关群", kind="group")
        self.daemon.add_thread(room_d_real, "真正所在企微群", kind="group")
        self.daemon.group_members[room_d_other] = [{"id": "wxid_self", "displayName": "演示账号小七"}]
        self.daemon.group_members[room_d_real] = [{"id": uid_d_cross, "displayName": "跨群企微", "nickname": "跨群企微"}]
        self.daemon.add_contact(uid_d_cross, "跨群企微", nickname="跨群企微", relation="non_contact")
        self.daemon.avatar_require_room[uid_d_cross] = {room_d_real}
        self.daemon.add_message(
            "m_oi_d_cross", room_d_other,
            "[Chat History] 群聊的聊天记录",
            type_=49, appMessageType=19, sender="wxid_self", server="94003",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "跨群企微", "text": "转到另一个群看下"},
                ],
            },
        )
        hid_d_cross = self.b.store.history_id("m_oi_d_cross", room_d_other, "94003")
        async with self.http.post(f"{self.base}/history/{hid_d_cross}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            p_d2 = await resp.json()
        self.assertEqual(p_d2["items"][0]["senderId"], uid_d_cross)
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{p_d2['items'][0]['avatarUrl']}"
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)
        self.assertIn((uid_d_cross, {"roomId": room_d_real}), self.daemon.avatar_refresh_requests)
        # Must NOT waste a refresh attempt with `room_d_other` because `group_members(room_d_other)` excluded uid_d_cross
        self.assertNotIn((uid_d_cross, {"roomId": room_d_other}), self.daemon.avatar_refresh_requests)

    async def test_bot_animated_sticker_native_combine_user_side_index_doc_reassignment_and_geo(self):
        """Bot-sent animated stickers in basic groups must combine cleanly even when user copy or forward
        has a different document ID / 1s skew, while unrelated external user stickers never false-match."""
        from datetime import datetime, timezone

        from telethon import types as tl_types

        self.daemon.add_thread("wxid_demo_kai", "DemoKai")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_demo_kai", -900001, "DemoKai")
        self.b.store.link("filehelper", -900002, "文件传输助手")
        self.b._self_wxid = "wxid_self"
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact("wxid_demo_kai", "DemoKai", nickname="DemoKai")

        # 4 messages from DemoKai's basic group: text, bot animated sticker (doc ID reassigned on user/forward),
        # location (MessageMediaGeo), and follow-up text.
        self.daemon.add_message("dk1", "wxid_demo_kai", "今天有点忙", type_=1, sender="wxid_demo_kai", server="61001")
        self.daemon.add_message("dk2", "wxid_demo_kai", "", type_=47, sender="wxid_demo_kai", server="61002")
        self.daemon.add_message(
            "dk3", "wxid_demo_kai", "办公点", type_=48, sender="wxid_demo_kai", server="61003",
            location={"name": "示例园区", "address": "示例区", "latitude": 31.23456, "longitude": 121.45678},
        )
        self.daemon.add_message("dk4", "wxid_demo_kai", "刚忙完手头的活", type_=1, sender="wxid_demo_kai", server="61004")

        def _doc_media(doc_id: int) -> tl_types.MessageMediaDocument:
            return tl_types.MessageMediaDocument(
                document=tl_types.Document(
                    id=doc_id, access_hash=0, file_reference=b"",
                    date=datetime.fromtimestamp(1764810600, tz=timezone.utc),
                    mime_type="video/webm", size=159039, dc_id=1,
                    attributes=[
                        tl_types.DocumentAttributeSticker(alt="😊", stickerset=tl_types.InputStickerSetEmpty()),
                        tl_types.DocumentAttributeVideo(duration=2.0, w=512, h=512, nosound=True),
                    ],
                )
            )

        t0 = 1764810600
        # Bot side indexes messages; for dk2 simulate bot upload getting doc:1001 at t0+10, while user sees
        # doc:2002 at t0+11 via on_user_sees_bot_message (and later forward arrives with reassigned doc:3003).
        bot_m1 = SimpleNamespace(id=101, date=datetime.fromtimestamp(t0, tz=timezone.utc), message="今天有点忙", media=None)
        bot_m2 = SimpleNamespace(id=102, date=datetime.fromtimestamp(t0 + 10, tz=timezone.utc), message="", media=_doc_media(1001))
        bot_m3 = SimpleNamespace(
            id=103, date=datetime.fromtimestamp(t0 + 20, tz=timezone.utc), message="",
            media=tl_types.MessageMediaGeo(geo=tl_types.GeoPoint(long=121.45678, lat=31.23456, access_hash=0)),
        )
        bot_m4 = SimpleNamespace(id=104, date=datetime.fromtimestamp(t0 + 30, tz=timezone.utc), message="刚忙完手头的活", media=None)

        for bm, wx_mid, wx_srv in ((bot_m1, "dk1", "61001"), (bot_m2, "dk2", "61002"), (bot_m3, "dk3", "61003"), (bot_m4, "dk4", "61004")):
            self.b._index_tg_fwd_msg(-900001, "bot", bm, "wxid_demo_kai", wx_mid, wx_srv, sender_kind="bot")
            self.b._pair(-900001, (bm.message or "", type(bm.media).__name__ if bm.media else ""), bot=("wxid_demo_kai", wx_mid, wx_srv))

        # User client receives the bot's animated sticker in the basic group with a different msg id, date+1s, and doc:2002
        user_sees_sticker = SimpleNamespace(
            chat_id=-900001,
            message=SimpleNamespace(
                id=502, date=datetime.fromtimestamp(t0 + 11, tz=timezone.utc), message="", media=_doc_media(2002),
            ),
        )
        await self.b.on_user_sees_bot_message(user_sees_sticker)

        # Forward all 4 messages to filehelper; simulate Telegram forwarding the sticker with doc:3003 at date=t0+11
        self.daemon.add_message(
            "local-comb-1", "filehelper",
            "[Chat History] 演示账号小七和DemoKai的聊天记录\nDemoKai: 今天有点忙\nDemoKai: [Sticker]\nDemoKai: [Location]\nDemoKai: 刚忙完手头的活",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
        )
        fwd_events = [
            tg_event(
                -900002, 801, "今天有点忙",
                date=datetime.fromtimestamp(t0 + 100, tz=timezone.utc),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ),
            tg_event(
                -900002, 802, "",
                date=datetime.fromtimestamp(t0 + 100, tz=timezone.utc),
                media=_doc_media(3003),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0 + 11, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ),
            tg_event(
                -900002, 803, "",
                date=datetime.fromtimestamp(t0 + 100, tz=timezone.utc),
                media=tl_types.MessageMediaGeo(geo=tl_types.GeoPoint(long=121.45678, lat=31.23456, access_hash=0)),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0 + 20, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ),
            tg_event(
                -900002, 804, "刚忙完手头的活",
                date=datetime.fromtimestamp(t0 + 100, tz=timezone.utc),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0 + 30, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ),
        ]
        for ev in fwd_events:
            await self.b.on_tg_message(ev)
        await self._wait_native_fwd_idle(-900002, "filehelper")

        # Must combine ALL 4 into ONE POST /forwards(mode="combine") — NOT split into 3 parts!
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["dk1", "dk2", "dk3", "dk4"])
        self.assertEqual(self.daemon.sends, [])
        for mid in (801, 802, 803, 804):
            self.assertIn(mid, self.b.user.deleted)

        # Safety check: an external user-sent sticker with a DIFFERENT doc.id at the exact same second as a
        # bridged user-sent sticker must NOT falsely match tg_fwd_index.
        self.b.store.index_tg_forward(
            -900001, "user", 601,
            tg_date=t0 + 50, sender_kind="user", media_uid="doc:7777", text_hash="",
            wx_thread="wxid_demo_kai", wx_msg="dk2", wx_server="61002",
        )
        ext_user_sticker = tg_event(
            -900002, 805, "",
            date=datetime.fromtimestamp(t0 + 200, tz=timezone.utc),
            media=_doc_media(8888),
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t0 + 50, tz=timezone.utc),
                from_id=tl_types.PeerUser(999),
            ),
        )
        self.assertEqual(self.b._lookup_native_fwd_candidates(ext_user_sticker.message), [])

    async def test_unsupported_combine_retries_separate_and_unsupported_forward_falls_back(self):
        """`unsupported_combine_message_type` should retry natively in `separate` mode (no TG re-upload),
        while terminal `unsupported_forward_message_type` falls back cleanly to regular send."""
        from datetime import datetime, timezone

        from telethon import types as tl_types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -900003, "Alice")
        self.b.store.link("filehelper", -900004, "文件传输助手")
        self.daemon.add_message("u1", "wxid_alice", "第一条", type_=1, sender="wxid_alice", server="62001")
        self.daemon.add_message("u2", "wxid_alice", "第二条", type_=1, sender="wxid_alice", server="62002")

        t0 = 1764811000
        for idx, (wid, srv, txt) in enumerate((("u1", "62001", "第一条"), ("u2", "62002", "第二条"))):
            self.b._index_tg_fwd_msg(
                -900003, "bot",
                SimpleNamespace(id=200 + idx, date=datetime.fromtimestamp(t0 + idx, tz=timezone.utc), message=txt, media=None),
                "wxid_alice", wid, srv, sender_kind="bot",
            )

        # Case 1: combine fails with terminal `unsupported_combine_message_type` -> retries `separate` natively
        self.daemon.forward_op_override = [
            {"state": "failed", "error": {"code": "unsupported_combine_message_type"}, "result": {"partial": False, "items": []}},
            None,
        ]
        for idx, txt in enumerate(("第一条", "第二条")):
            await self.b.on_tg_message(tg_event(
                -900004, 901 + idx, txt,
                date=datetime.fromtimestamp(t0 + 50, tz=timezone.utc),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0 + idx, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ))
        await self._wait_native_fwd_idle(-900004, "filehelper")

        self.assertEqual([f[0]["mode"] for f in self.daemon.forwards], ["combine", "separate"])
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["u1", "u2"])
        self.assertEqual(self.daemon.sends, [])
        self.assertNotIn(901, self.b.user.deleted)
        self.assertNotIn(902, self.b.user.deleted)

        # Case 2: terminal `unsupported_forward_message_type` falls back cleanly to regular send without error report
        self.daemon.forwards.clear()
        self.daemon.forward_op_override = {
            "state": "failed",
            "error": {"code": "unsupported_forward_message_type"},
            "result": {"partial": False, "items": []},
        }
        bot_msgs_before = len(self.b.bot.sent)
        await self.b.on_tg_message(tg_event(
            -900004, 903, "第一条",
            date=datetime.fromtimestamp(t0 + 60, tz=timezone.utc),
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t0, tz=timezone.utc),
                from_id=tl_types.PeerUser(777),
            ),
        ))
        await self._wait_native_fwd_idle(-900004, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(len(self.daemon.sends), 1)
        self.assertEqual(self.daemon.sends[0][0]["text"], "第一条")
        self.assertEqual(len(self.b.bot.sent), bot_msgs_before)

    async def test_history_normalizes_channels_placeholder_and_english_media_tags(self):
        """Card previews and Mini App history data render structured v4.0.0 chatHistory items with clean Chinese
        labels and normalize WeChat's Channels upgrade placeholder."""
        msg_v4 = {
            "type": 49,
            "appMessageType": 19,
            "chatHistory": {
                "title": "演示账号小七和DemoKai的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "DemoKai", "senderId": "wxid_demo_kai", "text": "今天有点忙"},
                    {"id": "1", "kind": "sticker", "senderName": "演示账号小七", "senderId": "wxid_self"},
                    {
                        "id": "2", "kind": "channels", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                        "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                    },
                    {
                        "id": "3", "kind": "file", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                        "title": "方案.pdf", "fileExtension": "pdf", "advertisedByteLength": 2048,
                    },
                ],
            },
        }
        parsed = parse_chat_history(msg_v4)
        self.assertEqual(
            parsed.preview_lines(max_items=4),
            [
                "DemoKai: 今天有点忙",
                "演示账号小七: [动画表情]",
                "DemoKai: [视频号]",
                "DemoKai: [文件] 方案.pdf",
            ],
        )

        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_message(
            "m_norm_1", "filehelper", "[Chat History] 演示账号小七和DemoKai的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="96001",
            chatHistory=msg_v4["chatHistory"],
        )
        hid = self.b.store.history_id("m_norm_1", "filehelper", "96001")
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        self.assertEqual(payload["items"][1]["body"], "[动画表情]")
        self.assertEqual(payload["items"][1]["mediaLabel"], "动画表情")
        self.assertEqual(payload["items"][2]["body"], "[视频号]")
        self.assertEqual(payload["items"][3]["body"], "[文件] 方案.pdf")
        self.assertEqual(payload["items"][3]["fileExt"], "pdf")
        self.assertEqual(payload["items"][3]["fileSize"], 2048)

    async def test_v400_chat_history_item_media_images_videos_files_nested_and_range(self):
        """v4.0.0 #943: download images (thumb + CDN -5103017 standard fallback), video (poster + HTTP Range 206),
        files (UTF-8 attachment), and nested chat-history item media (`3_0`), with error/auth/CSP checks."""
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.b.store.link("wxid_alice", -960, "Alice")

        img_thumb = _png(64, 64, (200, 210, 220))
        img_std = _png(320, 200, (120, 180, 240))
        vid_thumb = _png(120, 80, (40, 40, 40))
        vid_bytes = b"\x00\x00\x00\x18ftypmp42" + b"VIDEO_BODY_DATA_0123456789"
        pdf_bytes = b"%PDF-1.7\nhello world\n"
        nested_img = _png(96, 96, (90, 200, 110))

        self.daemon.add_message(
            "m_v4_media",
            "wxid_alice",
            "[Chat History] 项目资料汇总",
            type_=49,
            appMessageType=19,
            sender="wxid_alice",
            server="99001",
            chatHistory={
                "title": "项目资料汇总",
                "truncated": False,
                "items": [
                    {
                        "id": "0", "kind": "image", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-06T09:00:00+08:00",
                    },
                    {
                        "id": "1", "kind": "video", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-06T09:01:00+08:00", "durationSeconds": 15,
                    },
                    {
                        "id": "2", "kind": "file", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-06T09:02:00+08:00",
                        "title": "产品规格书.pdf", "fileExtension": "pdf", "advertisedByteLength": len(pdf_bytes),
                    },
                    {
                        "id": "3", "kind": "chat_history", "senderName": "Alice", "senderId": "wxid_alice",
                        "title": "早期讨论",
                        "items": [
                            {
                                "id": "3_0", "kind": "image", "senderName": "Alice", "senderId": "wxid_alice",
                                "sentAtText": "2026-12-01 14:20",
                            },
                            {
                                "id": "3_1", "kind": "link", "senderName": "Alice", "senderId": "wxid_alice",
                                "sentAtText": "2026-12-01 14:25",
                                "title": "设计规范", "text": "组件尺寸与颜色说明", "url": "https://example.com/spec",
                            },
                        ],
                    },
                    {
                        "id": "4", "kind": "image", "senderName": "Alice", "senderId": "wxid_alice",
                        "sentAt": "2026-12-06T09:05:00+08:00",
                    },
                ],
            },
        )
        # Item 0: image with thumbnail + original that downgrades to actualVariant="standard" on CDN -5103017
        self.daemon.item_media[("m_v4_media", "0")] = [
            {"id": "a0-orig", "itemId": "0", "kind": "image", "state": "pending", "variant": "original",
             "actualVariant": None, "contentType": "image/png", "advertisedByteLength": len(img_std), "byteLength": len(img_std)},
            {"id": "a0-thumb", "itemId": "0", "kind": "image", "state": "pending", "variant": "thumbnail",
             "actualVariant": None, "contentType": "image/png", "advertisedByteLength": len(img_thumb), "byteLength": len(img_thumb)},
        ]
        self.daemon.item_transfer_actual_variant["a0-orig"] = "standard"
        self.daemon.media_bytes["a0-orig"] = (img_std, "image/png")
        self.daemon.media_bytes["a0-thumb"] = (img_thumb, "image/png")

        # Item 1: video with video-kind thumbnail + normal mp4 (matches media_discovery.rs!)
        self.daemon.item_media[("m_v4_media", "1")] = [
            {"id": "a1-vid", "itemId": "1", "kind": "video", "state": "pending", "variant": "normal",
             "actualVariant": None, "contentType": "video/mp4", "advertisedByteLength": len(vid_bytes),
             "byteLength": len(vid_bytes), "filename": "video.mp4"},
            {"id": "a1-thumb", "itemId": "1", "kind": "video", "state": "pending", "variant": "thumbnail",
             "actualVariant": None, "contentType": "image/png", "advertisedByteLength": len(vid_thumb),
             "byteLength": len(vid_thumb), "filename": "video-thumbnail.jpg"},
        ]
        self.daemon.media_bytes["a1-vid"] = (vid_bytes, "video/mp4")
        self.daemon.media_bytes["a1-thumb"] = (vid_thumb, "image/png")

        # Item 2: file
        self.daemon.item_media[("m_v4_media", "2")] = [
            {"id": "a2-pdf", "itemId": "2", "kind": "file", "state": "pending", "variant": "original",
             "actualVariant": None, "contentType": "application/pdf", "advertisedByteLength": len(pdf_bytes),
             "byteLength": len(pdf_bytes), "filename": "产品规格书.pdf"},
        ]
        self.daemon.media_bytes["a2-pdf"] = (pdf_bytes, "application/pdf")

        # Item 3_0: nested image
        self.daemon.item_media[("m_v4_media", "3_0")] = [
            {"id": "a30-orig", "itemId": "3_0", "kind": "image", "state": "pending", "variant": "original",
             "actualVariant": None, "contentType": "image/png", "advertisedByteLength": len(nested_img), "byteLength": len(nested_img)},
        ]
        self.daemon.media_bytes["a30-orig"] = (nested_img, "image/png")

        # Item 4: expired image
        self.daemon.item_media[("m_v4_media", "4")] = [
            {"id": "a4-exp", "itemId": "4", "kind": "image", "state": "expired", "variant": "original",
             "actualVariant": None, "reason": "media_expired"},
        ]

        hid = self.b.store.history_id("m_v4_media", "wxid_alice", "99001")
        good_init = _make_init_data(self.bot_token, 999)

        # Shell page CSP must allow `media-src 'self' blob:` for `<video>`
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=h_{hid}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("media-src 'self' blob:", resp.headers.get("Content-Security-Policy", ""))

        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        items = payload["items"]
        self.assertEqual(payload["dateText"], "2026年12月6日")
        self.assertEqual(len(items), 5)
        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"

        # 1) Image thumbnail and full image (standard fallback on -5103017)
        async with self.http.get(host + items[0]["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), img_thumb)
        async with self.http.get(host + items[0]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), img_std)

        # 2) Video poster + video Range request (206 Partial Content + 416 invalid range)
        async with self.http.get(host + items[1]["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), vid_thumb)
        async with self.http.get(host + items[1]["mediaUrl"], headers={"Range": "bytes=0-11"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-11/{len(vid_bytes)}")
            self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(await r.read(), vid_bytes[:12])
        async with self.http.get(host + items[1]["mediaUrl"], headers={"Range": "bytes=99999-"}) as r:
            self.assertEqual(r.status, 416)

        # 3) File download with UTF-8 Content-Disposition attachment
        async with self.http.get(host + items[2]["fileUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("attachment;", r.headers.get("Content-Disposition", ""))
            self.assertIn("UTF-8''", r.headers.get("Content-Disposition", ""))
            self.assertEqual(await r.read(), pdf_bytes)

        # 4) Nested chat history dateText, link metadata, and nested item `3_0` media download
        nested = items[3]
        self.assertEqual(nested["nestedTitle"], "早期讨论")
        self.assertEqual(nested["nestedDateText"], "2026年12月1日")
        self.assertEqual(nested["nestedItems"][0]["timeText"], "14:20")
        self.assertEqual(nested["nestedItems"][1]["url"], "https://example.com/spec")
        async with self.http.get(host + nested["nestedItems"][0]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), nested_img)

        # 5) Expired item returns 410 JSON with Chinese message
        async with self.http.get(host + items[4]["mediaUrl"]) as r:
            self.assertEqual(r.status, 410)
            err = await r.json()
            self.assertEqual(err["code"], "media_expired")
            self.assertEqual(err["error"], "已过期")

        # 6) Security guards & cold allowlist re-verification after LRU eviction
        ticket = payload["ticket"]
        async with self.http.get(f"{self.base}/history/{hid}/item/999/media?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(f"{self.base}/history/{hid}/item/bad_id/media?ticket={ticket}") as r:
            self.assertEqual(r.status, 404)
        self.b.web_app._history_allowed.clear()
        async with self.http.get(host + nested["nestedItems"][0]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), nested_img)

    async def test_native_combine_stickers_and_channels_render_in_miniapp_and_card_preview(self):
        """Native Telegram combine-forward containing stickers (47 GIF, 49/8 shared, 47 WXGF w/ decode + fallback)
        and Video Channels (video post + image-only post) stores Channels metadata, shows enriched preview lines on
        the card, serves real stickers (cached) & Channels cover/Range-206 video in the Mini App, and recovers after
        cold allowlist eviction."""
        import re
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.daemon.add_thread("wxid_demo_kai", "DemoKai", kind="direct")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact("wxid_demo_kai", "DemoKai", nickname="DemoKai")
        self.b.store.link("wxid_demo_kai", -970001, "DemoKai")
        self.b.store.link("filehelper", -970002, "文件传输助手")

        # Build test media payloads: animated GIF sticker, PNG shared sticker, mock/bad WXGF, Channels cover & MP4
        gif_buf = io.BytesIO()
        gframes = [Image.new("RGBA", (64, 64), (i * 80, 140, 220, 255)) for i in range(3)]
        gframes[0].save(gif_buf, "GIF", save_all=True, append_images=gframes[1:], duration=80, loop=0)
        gif_sticker = gif_buf.getvalue()
        shared_sticker_png = _png(96, 96, (255, 160, 40))
        wxgf_decoded_png = _png(88, 88, (90, 220, 180))
        wxgf_preview_png = _png(80, 80, (200, 90, 90))
        wxgf_ok_raw = b"wxgf" + bytes([19, 0, 2]) + b"OK_WXGF_PAYLOAD"
        wxgf_bad_raw = b"wxgf" + bytes([19, 0, 2]) + b"BAD_WXGF_PAYLOAD"
        ch_cover_png = _png(180, 240, (30, 80, 150))
        ch_video_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"CHANNELS_VIDEO_PAYLOAD_0123456789"
        ch_photo_cover = _png(180, 180, (180, 120, 60))

        self.daemon.add_message(
            "sc_txt", "wxid_demo_kai", "看看这几个表情和视频号", type_=1,
            sender="wxid_demo_kai", server="71001", createdAt="2026-12-06T22:32:00+08:00",
        )
        self.daemon.add_message(
            "sc_st_gif", "wxid_demo_kai", "", type_=47, direction="outgoing",
            sender="wxid_self", server="71002", createdAt="2026-12-06T22:32:10+08:00",
        )
        self.daemon.media["sc_st_gif"] = [{
            "id": "asset-sc-gif", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/gif", "byteLength": len(gif_sticker),
        }]
        self.daemon.media_bytes["asset-sc-gif"] = (gif_sticker, "image/gif")

        self.daemon.add_message(
            "sc_st_49_8", "wxid_demo_kai", "", type_=49, appMessageType=8,
            sender="wxid_demo_kai", server="71003", createdAt="2026-12-06T22:34:00+08:00",
        )
        self.daemon.media["sc_st_49_8"] = [{
            "id": "asset-sc-49-8", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": len(shared_sticker_png),
        }]
        self.daemon.media_bytes["asset-sc-49-8"] = (shared_sticker_png, "image/png")

        self.daemon.add_message(
            "sc_st_wxgf", "wxid_demo_kai", "", type_=47,
            sender="wxid_demo_kai", server="71004", createdAt="2026-12-06T22:35:00+08:00",
        )
        self.daemon.media["sc_st_wxgf"] = [{
            "id": "asset-sc-wxgf", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/x-wxgf", "byteLength": len(wxgf_ok_raw),
            "preview": {"contentType": "image/png"},
        }]
        self.daemon.media_bytes["asset-sc-wxgf"] = (wxgf_ok_raw, "image/x-wxgf")
        self.daemon.media_bytes["asset-sc-wxgf#preview"] = (wxgf_preview_png, "image/png")

        self.daemon.add_message(
            "sc_st_wxgf_bad", "wxid_demo_kai", "", type_=47,
            sender="wxid_demo_kai", server="71005", createdAt="2026-12-06T22:36:00+08:00",
        )
        self.daemon.media["sc_st_wxgf_bad"] = [{
            "id": "asset-sc-wxgf-bad", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/x-wxgf", "byteLength": len(wxgf_bad_raw),
            "preview": {"contentType": "image/png"},
        }]
        self.daemon.media_bytes["asset-sc-wxgf-bad"] = (wxgf_bad_raw, "image/x-wxgf")
        self.daemon.media_bytes["asset-sc-wxgf-bad#preview"] = (wxgf_preview_png, "image/png")

        self.daemon.add_message(
            "sc_ch_vid", "wxid_demo_kai", "", type_=49, appMessageType=51,
            sender="wxid_demo_kai", server="71006", createdAt="2026-12-06T22:38:00+08:00",
            link={
                "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                "sourceName": "示例财经号",
                "description": "季度宏观前瞻解读",
                "durationSeconds": 45,
                "url": "https://support.weixin.qq.com/security/readtemplate?t=w_upgrade",
            },
        )
        self.daemon.media["sc_ch_vid"] = [
            {
                "id": "asset-ch-cover", "kind": "image", "state": "available",
                "variant": "thumbnail", "actualVariant": "thumbnail",
                "contentType": "image/png", "byteLength": len(ch_cover_png),
            },
            {
                "id": "asset-ch-video", "kind": "video", "state": "pending",
                "variant": "normal", "actualVariant": None,
                "contentType": "video/mp4", "advertisedByteLength": len(ch_video_mp4),
                "byteLength": len(ch_video_mp4), "filename": "channels.mp4",
            },
        ]
        self.daemon.media_bytes["asset-ch-cover"] = (ch_cover_png, "image/png")
        self.daemon.media_bytes["asset-ch-video"] = (ch_video_mp4, "video/mp4")

        self.daemon.add_message(
            "sc_ch_img", "wxid_demo_kai", "", type_=49, appMessageType=51,
            sender="wxid_demo_kai", server="71007", createdAt="2026-12-06T22:39:00+08:00",
            link={
                "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                "sourceName": "示例摄影志",
                "description": "秋日街拍合集",
            },
        )
        self.daemon.media["sc_ch_img"] = [{
            "id": "asset-ch-photo", "kind": "image", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": len(ch_photo_cover),
        }]
        self.daemon.media_bytes["asset-ch-photo"] = (ch_photo_cover, "image/png")

        # Index these 7 messages in tg_fwd_index and native-forward them into filehelper
        t0 = 1796567520
        specs = [
            ("sc_txt", "71001", "看看这几个表情和视频号", "bot", 777),
            ("sc_st_gif", "71002", "msg-st-gif", "user", 999),
            ("sc_st_49_8", "71003", "msg-st-49-8", "bot", 777),
            ("sc_st_wxgf", "71004", "msg-st-wxgf", "bot", 777),
            ("sc_st_wxgf_bad", "71005", "msg-st-wxgf-bad", "bot", 777),
            ("sc_ch_vid", "71006", "msg-ch-vid", "bot", 777),
            ("sc_ch_img", "71007", "msg-ch-img", "bot", 777),
        ]
        for idx, (wx_mid, srv, txt, skind, _tg_uid) in enumerate(specs):
            self.b._index_tg_fwd_msg(
                -970001, skind,
                SimpleNamespace(id=300 + idx, date=datetime.fromtimestamp(t0 + idx * 10, tz=timezone.utc), message=txt, media=None),
                "wxid_demo_kai", wx_mid, srv, sender_kind=skind,
            )

        # Daemon commits 49/19 with typical agent-wechat v4.0.0 output (stickers without item media; Channels with placeholder)
        self.daemon.add_message(
            "local-comb-1", "filehelper",
            "[Chat History] DemoKai和演示账号小七的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
            createdAt="2026-12-06T22:41:00+08:00",
            chatHistory={
                "title": "DemoKai和演示账号小七的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:32:00+08:00", "text": "看看这几个表情和视频号"},
                    {"id": "1", "kind": "sticker", "senderName": "演示账号小七", "senderId": "wxid_self",
                     "sentAt": "2026-12-06T22:32:10+08:00"},
                    {"id": "2", "kind": "sticker", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:34:00+08:00"},
                    {"id": "3", "kind": "sticker", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:35:00+08:00"},
                    {"id": "4", "kind": "sticker", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:36:00+08:00"},
                    {"id": "5", "kind": "channels", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:38:00+08:00",
                     "title": "当前微信版本不支持展示该内容，请升级至最新版本。"},
                    {"id": "6", "kind": "channels", "senderName": "DemoKai", "senderId": "wxid_demo_kai",
                     "sentAt": "2026-12-06T22:39:00+08:00",
                     "title": "当前微信版本不支持展示该内容，请升级至最新版本。"},
                ],
            },
        )

        card_calls: list[dict] = []

        def _capture_card(**kw):
            card_calls.append(kw)
            return _png(800, 220, (255, 255, 255))

        with mock.patch("bridge.cards.render_chat_history_card", side_effect=_capture_card):
            for idx, (_wx_mid, _srv, txt, _skind, tg_uid) in enumerate(specs):
                await self.b.on_tg_message(tg_event(
                    -970002, 1001 + idx, txt,
                    date=datetime.fromtimestamp(t0 + 200, tz=timezone.utc),
                    fwd_from=tl_types.MessageFwdHeader(
                        date=datetime.fromtimestamp(t0 + idx * 10, tz=timezone.utc),
                        from_id=tl_types.PeerUser(tg_uid),
                    ),
                ))
            await self._wait_native_fwd_idle(-970002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        # Extract hid from user-owned card caption
        card_sent = next(s for s in self.b.user.sent if s.chat == -970002 and s.file is not None)
        m_hid = re.search(r"startapp=h_([A-Za-z0-9]+)", card_sent.kwargs.get("caption") or "")
        self.assertIsNotNone(m_hid)
        hid = m_hid.group(1)

        # Verify source_json persisted Channels metadata
        row = self.b.store.get_history(hid)
        self.assertIsNotNone(row)
        self.assertEqual(row["sources"][5]["channels"]["author"], "示例财经号")
        self.assertEqual(row["sources"][5]["channels"]["description"], "季度宏观前瞻解读")
        self.assertEqual(row["sources"][6]["channels"]["author"], "示例摄影志")

        # Verify history.html includes new sticker & Channels UI components
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=h_{hid}") as resp:
            self.assertEqual(resp.status, 200)
            html_page = await resp.text()
            for marker in ("msg-sticker", "msg-channels", "msg-channels-info", "videoLoading"):
                self.assertIn(marker, html_page)

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        items = payload["items"]
        self.assertEqual(len(items), 7)
        # All 4 stickers have mediaUrl
        for st_idx in (1, 2, 3, 4):
            self.assertEqual(items[st_idx]["kind"], "sticker")
            self.assertTrue(items[st_idx]["mediaUrl"], f"sticker {st_idx} missing mediaUrl")

        # Channels video post has author, desc, duration, thumbUrl, and playable mediaUrl
        ch_vid_item = items[5]
        self.assertEqual(ch_vid_item["channelsAuthor"], "示例财经号")
        self.assertEqual(ch_vid_item["channelsDesc"], "季度宏观前瞻解读")
        self.assertEqual(ch_vid_item["durationSeconds"], 45)
        self.assertTrue(ch_vid_item["thumbUrl"])
        self.assertTrue(ch_vid_item["mediaUrl"])

        # Channels image-only post has author, desc, thumbUrl, and NO video mediaUrl
        ch_img_item = items[6]
        self.assertEqual(ch_img_item["channelsAuthor"], "示例摄影志")
        self.assertEqual(ch_img_item["channelsDesc"], "秋日街拍合集")
        self.assertTrue(ch_img_item["thumbUrl"])
        self.assertEqual(ch_img_item["mediaUrl"], "")

        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"
        self.daemon.content_requests.clear()

        # 1) GIF sticker served with image/gif and cached on 2nd fetch
        async with self.http.get(host + items[1]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/gif")
            self.assertEqual(await r.read(), gif_sticker)
        reqs_after_first = len(self.daemon.content_requests)
        async with self.http.get(host + items[1]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), gif_sticker)
        self.assertEqual(len(self.daemon.content_requests), reqs_after_first)

        # 2) Shared 49/8 sticker served as image/png
        async with self.http.get(host + items[2]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/png")
            self.assertEqual(await r.read(), shared_sticker_png)

        # 3) WXGF sticker: decoded via wxgf_to_web_image when valid; falls back to #preview PNG when decode raises
        def _fake_wxgf_decode(raw: bytes, _ff: str, **_kw):
            if raw == wxgf_ok_raw:
                return wxgf_decoded_png, "image/png"
            raise ValueError("corrupt wxgf")

        with mock.patch("bridge.stickers.find_ffmpeg", return_value="ffmpeg"), \
             mock.patch("bridge.stickers.wxgf_to_web_image", side_effect=_fake_wxgf_decode):
            async with self.http.get(host + items[3]["mediaUrl"]) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.content_type, "image/png")
                self.assertEqual(await r.read(), wxgf_decoded_png)
            async with self.http.get(host + items[4]["mediaUrl"]) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.content_type, "image/png")
                self.assertEqual(await r.read(), wxgf_preview_png)

        # 4) Channels cover + video Range 206 + image-only cover
        async with self.http.get(host + ch_vid_item["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/png")
            self.assertEqual(await r.read(), ch_cover_png)
        async with self.http.get(host + ch_vid_item["mediaUrl"], headers={"Range": "bytes=0-11"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.content_type, "video/mp4")
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-11/{len(ch_video_mp4)}")
            self.assertEqual(await r.read(), ch_video_mp4[:12])
        async with self.http.get(host + ch_img_item["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), ch_photo_cover)

        # 5) Cold allowlist eviction still rehydrates and serves sticker & Channels media
        self.b.web_app._history_allowed.clear()
        self.b.web_app._history_sticker_cache.clear()
        self.b.web_app._history_sticker_cache_bytes = 0
        async with self.http.get(host + items[2]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), shared_sticker_png)
        self.b.web_app._history_allowed.clear()
        async with self.http.get(host + ch_vid_item["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), ch_cover_png)

        # 6) Check card preview lines when a Channels item appears in the first 4 rows
        card_calls.clear()
        self.daemon.add_message(
            "m_card_ch", "filehelper", "[Chat History] 示例记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95099",
            chatHistory={
                "title": "示例记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "channels", "senderName": "DemoKai",
                     "title": "当前微信版本不支持展示该内容，请升级至最新版本。"},
                ],
            },
        )
        self.b.store.save_history_sources(
            "filehelper", wx_msg="m_card_ch", wx_server="95099",
            sources=[{
                "id": "sc_ch_vid", "type": 49, "appMessageType": 51, "senderName": "DemoKai",
                "channels": {"author": "示例财经号", "description": "季度宏观前瞻解读", "durationSeconds": 45},
            }],
        )
        with mock.patch("bridge.cards.render_chat_history_card", side_effect=_capture_card):
            await self.b.handle_event({
                "cursor": "99", "kind": "message.committed",
                "data": {"messageId": "m_card_ch", "threadId": "filehelper", "origin": "live", "direction": "outgoing"},
            })
        self.assertEqual(card_calls[-1]["preview_lines"], ["DemoKai: [视频号] 季度宏观前瞻解读"])

    async def test_phone_forwarded_and_precommit_history_recovers_stickers_channels_and_guards_ambiguity(self):
        """Phone-forwarded 49/19 (without saved sources) and nested histories recover local stickers & Video Channels
        by (kind, sender, timestamp) while refusing ambiguous same-minute matches; pre-commit synthetic histories
        (`wx_msg=""`) also serve sticker & Channels media cleanly."""
        self.daemon.add_thread("wxid_demo_kai", "DemoKai", kind="direct")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact("wxid_demo_kai", "DemoKai", nickname="DemoKai")

        st_self_png = _png(72, 72, (40, 200, 120))
        st_peer_png = _png(72, 72, (220, 100, 40))
        ch_cover_png = _png(140, 200, (50, 90, 170))
        ch_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"PHONE_RECOVERED_CHANNELS_VIDEO"

        # Original messages in the 1:1 thread with DemoKai
        self.daemon.add_message(
            "p_st_self", "wxid_demo_kai", "", type_=47, direction="outgoing",
            sender="wxid_self", server="81001", createdAt="2026-12-06T22:32:10+08:00",
        )
        self.daemon.media["p_st_self"] = [{
            "id": "asset-p-self", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": len(st_self_png),
        }]
        self.daemon.media_bytes["asset-p-self"] = (st_self_png, "image/png")

        self.daemon.add_message(
            "p_st_peer", "wxid_demo_kai", "", type_=47, direction="incoming",
            sender="wxid_demo_kai", server="81002", createdAt="2026-12-06T22:36:18+08:00",
        )
        self.daemon.media["p_st_peer"] = [{
            "id": "asset-p-peer", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": len(st_peer_png),
        }]
        self.daemon.media_bytes["asset-p-peer"] = (st_peer_png, "image/png")

        self.daemon.add_message(
            "p_ch_peer", "wxid_demo_kai", "", type_=49, appMessageType=51, direction="incoming",
            sender="wxid_demo_kai", server="81003", createdAt="2026-12-06T22:38:05+08:00",
            link={
                "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                "sourceName": "示例财经观察",
                "description": "利率决议速览",
                "durationSeconds": 32,
            },
        )
        self.daemon.media["p_ch_peer"] = [
            {
                "id": "asset-p-ch-cov", "kind": "image", "state": "available",
                "variant": "thumbnail", "actualVariant": "thumbnail",
                "contentType": "image/png", "byteLength": len(ch_cover_png),
            },
            {
                "id": "asset-p-ch-vid", "kind": "video", "state": "available",
                "variant": "normal", "actualVariant": "normal",
                "contentType": "video/mp4", "byteLength": len(ch_mp4),
            },
        ]
        self.daemon.media_bytes["asset-p-ch-cov"] = (ch_cover_png, "image/png")
        self.daemon.media_bytes["asset-p-ch-vid"] = (ch_mp4, "video/mp4")

        # Two stickers from DemoKai in the SAME minute (22:40) -> ambiguous for minute-only timestamp
        for mid, ts in (("p_amb_1", "2026-12-06T22:40:10+08:00"), ("p_amb_2", "2026-12-06T22:40:45+08:00")):
            self.daemon.add_message(
                mid, "wxid_demo_kai", "", type_=47, direction="incoming",
                sender="wxid_demo_kai", server=f"81_{mid}", createdAt=ts,
            )

        # Phone-forwarded 49/19 in filehelper with NO saved `sources`
        self.daemon.add_message(
            "m_phone_49_19", "filehelper",
            "[Chat History] DemoKai和演示账号小七的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="82001",
            createdAt="2026-12-06T22:45:00+08:00",
            chatHistory={
                "title": "DemoKai和演示账号小七的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "sticker", "senderName": "演示账号小七", "sentAt": "2026-12-06T22:32:10+08:00"},
                    {"id": "1", "kind": "sticker", "senderName": "DemoKai", "sentAtText": "2026-12-06 22:36"},
                    {
                        "id": "2", "kind": "channels", "senderName": "DemoKai",
                        "sentAtText": "2026-12-06 22:38",
                        "title": "当前微信版本不支持展示该内容，请升级至最新版本。",
                    },
                    {"id": "3", "kind": "sticker", "senderName": "DemoKai", "sentAtText": "2026-12-06 22:40"},
                    {
                        "id": "4", "kind": "channels", "senderName": "DemoKai",
                        "sentAt": "2026-12-05T10:00:00+08:00", "title": "往期精选专题",
                    },
                    {
                        "id": "5", "kind": "chat_history", "senderName": "DemoKai",
                        "title": "嵌套聊天记录",
                        "items": [
                            {"id": "5_0", "kind": "sticker", "senderName": "DemoKai",
                             "sentAt": "2026-12-06T22:36:18+08:00"},
                        ],
                    },
                ],
            },
        )

        hid = self.b.store.history_id("m_phone_49_19", "filehelper", "82001")
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        items = payload["items"]
        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"

        # Item 0 (self sticker, exact second) & Item 1 (peer sticker, unique minute) recovered!
        self.assertTrue(items[0]["mediaUrl"])
        self.assertTrue(items[1]["mediaUrl"])
        async with self.http.get(host + items[0]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), st_self_png)
        async with self.http.get(host + items[1]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), st_peer_png)

        # Item 2 (peer Channels, unique minute) recovered with real author/desc/duration + cover & video!
        self.assertEqual(items[2]["channelsAuthor"], "示例财经观察")
        self.assertEqual(items[2]["channelsDesc"], "利率决议速览")
        self.assertEqual(items[2]["durationSeconds"], 32)
        async with self.http.get(host + items[2]["thumbUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), ch_cover_png)
        async with self.http.get(host + items[2]["mediaUrl"], headers={"Range": "bytes=0-15"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(await r.read(), ch_mp4[:16])

        # Item 3 (ambiguous same-minute sticker) must NOT be falsely matched
        self.assertEqual(items[3]["mediaUrl"], "")

        # Item 4 (metadata-only Channels without local message) preserves real title cleanly
        self.assertEqual(items[4]["channelsDesc"], "往期精选专题")
        self.assertEqual(items[4]["thumbUrl"], "")
        self.assertEqual(items[4]["mediaUrl"], "")
        self.assertFalse(items[4]["isMedia"])

        # Item 5_0 (nested sticker) recovered & serves bytes
        nested_st = items[5]["nestedItems"][0]
        self.assertTrue(nested_st["mediaUrl"])
        async with self.http.get(host + nested_st["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), st_peer_png)

        # Case B: Pre-commit synthetic combine forward (`wx_msg=""` with `wx_server` set) serves media from sources
        hid_synth = self.b.store.save_history_sources(
            "filehelper",
            wx_msg="",
            wx_server="95888",
            sources=[
                {
                    "id": "p_st_peer", "type": 47, "threadId": "wxid_demo_kai",
                    "senderId": "wxid_demo_kai", "senderName": "DemoKai",
                    "createdAt": "2026-12-06T22:36:18+08:00",
                },
                {
                    "id": "p_ch_peer", "type": 49, "appMessageType": 51, "threadId": "wxid_demo_kai",
                    "senderId": "wxid_demo_kai", "senderName": "DemoKai",
                    "createdAt": "2026-12-06T22:38:05+08:00",
                    "channels": {"author": "示例财经观察", "description": "利率决议速览", "durationSeconds": 32},
                },
            ],
        )
        self.assertIsNotNone(hid_synth)
        self.assertEqual(self.b.store.get_history(hid_synth)["wx_msg"], "")
        async with self.http.post(f"{self.base}/history/{hid_synth}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            synth_payload = await resp.json()
        self.assertEqual(len(synth_payload["items"]), 2)
        self.assertTrue(synth_payload["items"][0]["mediaUrl"])
        self.assertTrue(synth_payload["items"][1]["thumbUrl"])
        self.assertTrue(synth_payload["items"][1]["mediaUrl"])

        # Evict allowlist and verify pre-commit synthetic media still streams via rehydration
        self.b.web_app._history_allowed.clear()
        async with self.http.get(host + synth_payload["items"][0]["mediaUrl"]) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), st_peer_png)
        self.b.web_app._history_allowed.clear()
        async with self.http.get(host + synth_payload["items"][1]["mediaUrl"], headers={"Range": "bytes=0-9"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(await r.read(), ch_mp4[:10])

    async def test_native_combine_recovers_unindexed_group_mention_and_midbatch_history(self):
        """Multi-select forwards mixing older/unindexed bridged messages (pre-tg_fwd_index or U+2005 drift)
        with indexed siblings recover the original WeChat messages from the source thread instead of splitting
        the combine forward, while external owner forwards and ambiguous ties fall back safely."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        room = "demo_ops@chatroom"
        self.daemon.add_thread(room, "示例合规对接群", kind="group")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "演示账号小七", nickname="演示账号小七")
        self.daemon.add_contact("wxid_demo_ops", "示例顾问-Demo", nickname="示例顾问-Demo")
        self.b.store.link(room, -980001, "示例合规对接群")
        self.b.store.link("filehelper", -980002, "文件传输助手")
        self.b.names[(room, "wxid_demo_ops")] = "示例顾问-Demo"

        # Case 1: Leading message is an older pre-tg_fwd_index group @mention notice with U+2005 + [咖啡] emoji,
        # followed by 3 indexed messages (user CSV file + 2 bot replies). Must combine ALL 4 into ONE card!
        t_old = int(datetime.fromisoformat("2026-12-01T10:00:00+08:00").timestamp())
        t_new = int(datetime.fromisoformat("2026-12-06T12:30:00+08:00").timestamp())

        self.daemon.add_message(
            "g_old_1", room,
            "@演示账号小七\u2005\n【11月示例申报通知】\n请帮忙在9日前提供报表。谢谢！[咖啡]",
            type_=1, sender="wxid_demo_ops", server="88001",
            createdAt="2026-12-01T10:00:00+08:00",
        )
        self.daemon.add_message(
            "g_file_2", room, "示例月度申报.csv",
            type_=49, appMessageType=6, direction="outgoing", sender="wxid_self", server="88002",
            createdAt="2026-12-06T12:30:00+08:00",
            link={"title": "示例月度申报.csv"},
        )
        self.daemon.add_message(
            "g_ack_3", room, "收到", type_=1, sender="wxid_demo_ops", server="88003",
            createdAt="2026-12-06T12:31:00+08:00",
        )
        self.daemon.add_message(
            "g_ack_4", room, "收到", type_=1, sender="wxid_demo_ops", server="88004",
            createdAt="2026-12-06T12:31:15+08:00",
        )

        # Only M2, M3, M4 are indexed in tg_fwd_index; M1 deliberately has NO tg_fwd_index row!
        csv_media = tl_types.MessageMediaDocument(
            document=tl_types.Document(
                id=44001, access_hash=0, file_reference=b"",
                date=datetime.fromtimestamp(t_new, tz=timezone.utc),
                mime_type="text/csv", size=128, dc_id=1,
                attributes=[tl_types.DocumentAttributeFilename(file_name="示例月度申报.csv")],
            )
        )
        self.b._index_tg_fwd_msg(
            -980001, "user",
            SimpleNamespace(id=502, date=datetime.fromtimestamp(t_new, tz=timezone.utc), message="", media=csv_media),
            room, "g_file_2", "88002", sender_kind="user",
        )
        self.b._index_tg_fwd_msg(
            -980001, "bot",
            SimpleNamespace(id=503, date=datetime.fromtimestamp(t_new + 60, tz=timezone.utc), message="示例顾问-Demo：\n收到", media=None),
            room, "g_ack_3", "88003", sender_kind="bot",
        )
        self.b._index_tg_fwd_msg(
            -980001, "bot",
            SimpleNamespace(id=504, date=datetime.fromtimestamp(t_new + 75, tz=timezone.utc), message="示例顾问-Demo：\n收到", media=None),
            room, "g_ack_4", "88004", sender_kind="bot",
        )

        self.daemon.add_message(
            "local-comb-1", "filehelper", "[Chat History] 群聊的聊天记录",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
            createdAt="2026-12-07T12:38:00+08:00",
            chatHistory={
                "title": "群聊的聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "示例顾问-Demo", "text": "【11月示例申报通知】"},
                    {"id": "1", "kind": "file", "senderName": "演示账号小七", "title": "示例月度申报.csv"},
                    {"id": "2", "kind": "text", "senderName": "示例顾问-Demo", "text": "收到"},
                    {"id": "3", "kind": "text", "senderName": "示例顾问-Demo", "text": "收到"},
                ],
            },
        )

        # Forward all 4 into filehelper: M1 has `🔔@我：` header and space-normalized mention (no U+2005)
        await self.b.on_tg_message(tg_event(
            -980002, 1201,
            "示例顾问-Demo 🔔@我：\n@演示账号小七\n【11月示例申报通知】\n请帮忙在9日前提供报表。谢谢！☕",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t_old + 2, tz=timezone.utc),
                from_id=tl_types.PeerUser(777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1202, "",
            media=csv_media,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t_new, tz=timezone.utc),
                from_id=tl_types.PeerUser(999),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1203, "示例顾问-Demo：\n收到",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t_new + 60, tz=timezone.utc),
                from_id=tl_types.PeerUser(777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1204, "示例顾问-Demo：\n收到",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(t_new + 75, tz=timezone.utc),
                from_id=tl_types.PeerUser(777),
            ),
        ))
        await self._wait_native_fwd_idle(-980002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(
            self.daemon.forwards[0][0]["messageIds"],
            ["g_old_1", "g_file_2", "g_ack_3", "g_ack_4"],
        )
        self.assertEqual(self.daemon.sends, [])
        for mid in (1201, 1202, 1203, 1204):
            self.assertIn(mid, self.b.user.deleted)

        # Case 2: Unindexed user text + unindexed bot file in the MIDDLE of an indexed batch must NOT shred it
        self.daemon.forwards.clear()
        self.daemon.add_message(
            "g_mid_u", room, "好的我核对一下表格",
            type_=1, direction="outgoing", sender="wxid_self", server="88005",
            createdAt="2026-12-06T12:30:20+08:00",
        )
        self.daemon.add_message(
            "g_mid_pdf", room, "核对清单.pdf",
            type_=49, appMessageType=6, direction="incoming", sender="wxid_demo_ops", server="88006",
            createdAt="2026-12-06T12:30:40+08:00",
            link={"title": "核对清单.pdf"},
        )
        pdf_media = tl_types.MessageMediaDocument(
            document=tl_types.Document(
                id=44002, access_hash=0, file_reference=b"",
                date=datetime.fromtimestamp(t_new + 40, tz=timezone.utc),
                mime_type="application/pdf", size=512, dc_id=1,
                attributes=[tl_types.DocumentAttributeFilename(file_name="核对清单.pdf")],
            )
        )
        await self.b.on_tg_message(tg_event(
            -980002, 1211, "", media=csv_media,
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_new, tz=timezone.utc), from_id=tl_types.PeerUser(999)),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1212, "好的我核对一下表格",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_new + 21, tz=timezone.utc), from_id=tl_types.PeerUser(999)),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1213, "示例顾问-Demo：", media=pdf_media,
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_new + 41, tz=timezone.utc), from_id=tl_types.PeerUser(777)),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1214, "示例顾问-Demo：\n收到",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_new + 60, tz=timezone.utc), from_id=tl_types.PeerUser(777)),
        ))
        await self._wait_native_fwd_idle(-980002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(
            self.daemon.forwards[0][0]["messageIds"],
            ["g_file_2", "g_mid_u", "g_mid_pdf", "g_ack_3"],
        )
        self.assertEqual(self.daemon.sends, [])

        # Case 3: All-unindexed batch of bot-relayed group messages narrows source thread via `self.names`
        self.daemon.forwards.clear()
        self.daemon.add_message(
            "g_old_2", room, "补充：请一并确认税号信息",
            type_=1, sender="wxid_demo_ops", server="88007",
            createdAt="2026-12-01T10:01:00+08:00",
        )
        await self.b.on_tg_message(tg_event(
            -980002, 1221,
            "示例顾问-Demo 🔔@我：\n@演示账号小七\n【11月示例申报通知】\n请帮忙在9日前提供报表。谢谢！☕",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_old + 1, tz=timezone.utc), from_id=tl_types.PeerUser(777)),
        ))
        await self.b.on_tg_message(tg_event(
            -980002, 1222, "示例顾问-Demo：\n补充：请一并确认税号信息",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_old + 61, tz=timezone.utc), from_id=tl_types.PeerUser(777)),
        ))
        await self._wait_native_fwd_idle(-980002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["g_old_1", "g_old_2"])
        self.assertEqual(self.daemon.sends, [])

        # Case 4: External owner forward (e.g. Saved Messages) falls back in-order before a follow-up typed message,
        # and tied duplicate WeChat messages in the exact same second are never guessed.
        self.daemon.forwards.clear()
        self.daemon.sends.clear()
        await self.b.on_tg_message(tg_event(
            -980002, 1231, "我的个人备忘录内容",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_new + 500, tz=timezone.utc), from_id=tl_types.PeerUser(999)),
        ))
        await self.b.on_tg_message(tg_event(-980002, 1232, "顺便记一下"))
        await self._wait_native_fwd_idle(-980002, "filehelper")
        self.assertEqual(self.daemon.forwards, [])
        self.assertEqual([s[0]["text"] for s in self.daemon.sends], ["我的个人备忘录内容", "顺便记一下"])

        self.daemon.forwards.clear()
        self.daemon.sends.clear()
        self.daemon.add_message("g_tie_1", room, "ok", type_=1, sender="wxid_demo_ops", server="88010", createdAt="2026-12-06T12:35:00+08:00")
        self.daemon.add_message("g_tie_2", room, "ok", type_=1, sender="wxid_demo_ops", server="88011", createdAt="2026-12-06T12:35:00+08:00")
        t_tie = int(datetime.fromisoformat("2026-12-06T12:35:00+08:00").timestamp())
        await self.b.on_tg_message(tg_event(
            -980002, 1241, "示例顾问-Demo：\nok",
            fwd_from=tl_types.MessageFwdHeader(date=datetime.fromtimestamp(t_tie, tz=timezone.utc), from_id=tl_types.PeerUser(777)),
        ))
        await self._wait_native_fwd_idle(-980002, "filehelper")
        self.assertEqual(self.daemon.forwards, [])
        self.assertEqual(len(self.daemon.sends), 1)

    async def test_history_viewer_emits_mini_app_reader_urls_for_links_and_inline_urls(self):
        from bridge.web import load_text

        room = "demo_links@chatroom"
        self.daemon.add_thread(room, "链接分享群", kind="group")
        self.daemon.add_contact("wxid_self", "我", nickname="我")
        self.b.store.link(room, -899, "链接分享群")

        oa_url = "https://mp.weixin.qq.com/s/hist_oa_1"
        bili_url = "https://b23.tv/histVid1"
        dy_url = "https://v.douyin.com/HistDy1/"
        xhs_url = "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
        inline_url = "https://example.com/post/42"
        tg_url = "https://t.me/demo_group/7"
        nested_oa_url = "https://mp.weixin.qq.com/s/hist_nested_2"
        nested_xhs_url = "https://www.xiaohongshu.com/explore/11223344556677889900aabb"
        self.daemon.add_message(
            "m_hist_links",
            room,
            "[Chat History] 链接分享记录",
            type_=49,
            appMessageType=19,
            sender="wxid_alice",
            server="9901",
            createdAt="2026-12-09T10:00:00+08:00",
            chatHistory={
                "title": "链接分享记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "link", "senderName": "Alice", "title": "公众号文章", "url": oa_url},
                    {"id": "1", "kind": "text", "senderName": "Alice", "text": f"看看 {inline_url}、{bili_url}、{xhs_url} 和 {tg_url}"},
                    {"id": "2", "kind": "link", "senderName": "Alice", "title": "Telegram", "url": tg_url},
                    {"id": "3", "kind": "link", "senderName": "Alice", "title": "抖音视频", "url": dy_url},
                    {"id": "4", "kind": "link", "senderName": "Alice", "title": "小红书", "url": xhs_url},
                    {
                        "id": "5", "kind": "chat_history", "senderName": "Alice", "title": "嵌套记录",
                        "items": [
                            {"id": "5_0", "kind": "link", "senderName": "Bob", "title": "嵌套公众号", "url": nested_oa_url},
                            {"id": "5_1", "kind": "link", "senderName": "Bob", "title": "嵌套小红书", "url": nested_xhs_url},
                        ],
                    },
                ],
            },
        )
        hid = self.b.store.history_id("m_hist_links", room, "9901")
        good_init = _make_init_data(self.bot_token, 999)

        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        it_oa, _it_txt, it_tg, it_dy, it_xhs, it_nested = payload["items"]
        # Cross-origin targets (OA, Douyin, Bilibili, plain web) emit `t.me/<bot>/<app>?startapp=r_<aid>`
        # so history.html opens them in a separate Mini App sheet inside Telegram via `web_app_open_tg_link`.
        self.assertTrue(it_oa["readerUrl"].startswith("https://t.me/mybot/app?startapp=r_"), it_oa["readerUrl"])
        self.assertEqual(it_tg["readerUrl"], "")
        self.assertTrue(it_dy["readerUrl"].startswith("https://t.me/mybot/app?startapp=r_"), it_dy["readerUrl"])
        self.assertTrue(
            it_nested["nestedItems"][0]["readerUrl"].startswith("https://t.me/mybot/app?startapp=r_"),
            it_nested["nestedItems"][0]["readerUrl"],
        )

        async with self.http.get(f"{self.base}/?tgWebAppStartParam={it_oa['readerUrl'].rsplit('startapp=', 1)[1]}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(oa_url, await resp.text())

        # Same-origin Xiaohongshu keeps /read/{aid}?back=1 for cards, nested items, and inline URLs
        self.assertTrue(it_xhs["readerUrl"].startswith("/wxcall/read/") and it_xhs["readerUrl"].endswith("?back=1"))
        nested_xhs_rurl = it_nested["nestedItems"][1]["readerUrl"]
        self.assertTrue(nested_xhs_rurl.startswith("/wxcall/read/") and nested_xhs_rurl.endswith("?back=1"))
        self.assertEqual(set(payload["readerLinks"].keys()), {inline_url, bili_url, xhs_url})
        self.assertTrue(payload["readerLinks"][inline_url].startswith("https://t.me/mybot/app?startapp=r_"))
        self.assertTrue(payload["readerLinks"][bili_url].startswith("https://t.me/mybot/app?startapp=r_"))
        self.assertTrue(payload["readerLinks"][xhs_url].endswith("?back=1"))
        self.assertNotIn(tg_url, payload["readerLinks"])

        self.b.cfg.bridge.links_in_app = False
        try:
            async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
                self.assertEqual(resp.status, 200)
                payload_links_off = await resp.json()
            self.assertEqual(payload_links_off["items"][0]["readerUrl"], "")
            self.assertNotIn(inline_url, payload_links_off["readerLinks"])
            self.assertTrue(payload_links_off["readerLinks"][bili_url].startswith("https://t.me/mybot/app?startapp=r_"))
            self.assertTrue(payload_links_off["readerLinks"][xhs_url].endswith("?back=1"))

            self.b.cfg.bridge.xhs_reader = False
            async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
                self.assertEqual(resp.status, 200)
                payload_off = await resp.json()
            self.assertEqual(payload_off["items"][4]["readerUrl"], "")
            self.assertEqual(list(payload_off["readerLinks"].keys()), [bili_url])
        finally:
            self.b.cfg.bridge.links_in_app = True
            self.b.cfg.bridge.xhs_reader = True

        html_src = load_text("history.html")
        self.assertIn("openShareUrl(item.url, item.readerUrl || '')", html_src)
        self.assertIn("openShareUrl(u, readerLinks[u] || '')", html_src)
        self.assertIn("if (/^https:\\/\\/t\\.me(\\/|$)/i.test(readerUrl))", html_src)
        self.assertIn("post('web_app_open_tg_link', {path_full: rp})", html_src)
        self.assertIn("mp\\.weixin\\.qq\\.com", html_src)

    async def test_v46_history_video_and_channels_on_demand_streaming_and_head(self):
        from bridge.formatting import MEDIA_REASONS

        for code in ("media_not_available", "unsupported_image_size", "unsupported_image_variant"):
            self.assertIn(code, MEDIA_REASONS)

        self.b.web_app.invalidate_all_caches()

        vid_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"HISTORY_VIDEO_STREAM_" * 6)
        ch_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"CHANNELS_VIDEO_STREAM_" * 5)

        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_message(
            "src_ch_v46", "wxid_alice", "", type_=49, appMessageType=51,
            sender="wxid_alice", server="88101",
            link={"sourceName": "旅行号", "description": "海边日落", "durationSeconds": 20},
        )
        self.daemon.media["src_ch_v46"] = [
            {"id": "a_ch_v46", "kind": "video", "state": "pending", "retryable": True,
             "variant": "normal", "actualVariant": None, "contentType": "video/mp4",
             "advertisedByteLength": len(ch_bytes), "filename": "sunset.mp4"},
        ]
        self.daemon.media_bytes["a_ch_v46"] = (ch_bytes, "video/mp4")

        self.daemon.add_message(
            "m_v46_hist", "wxid_alice", "[Chat History] v4.6 流式视频测试",
            type_=49, appMessageType=19, sender="wxid_alice", server="88102",
            chatHistory={
                "title": "v4.6 流式视频测试",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "video", "senderName": "Alice", "title": "demo.mp4",
                     "sentAt": "2026-12-11T10:00:00+08:00"},
                    {"id": "1", "kind": "channels", "senderName": "Alice", "title": "海边日落",
                     "sentAt": "2026-12-11T10:01:00+08:00"},
                    {"id": "2", "kind": "video", "senderName": "Alice", "title": "expired.mp4",
                     "sentAt": "2026-12-11T10:02:00+08:00"},
                    {"id": "3", "kind": "video", "senderName": "Alice", "title": "huge.mp4",
                     "sentAt": "2026-12-11T10:03:00+08:00"},
                ],
            },
        )
        self.daemon.item_media[("m_v46_hist", "0")] = [
            {"id": "a_hv_v46", "itemId": "0", "kind": "video", "state": "pending", "retryable": True,
             "variant": "normal", "actualVariant": None, "contentType": "video/mp4",
             "advertisedByteLength": len(vid_bytes), "filename": "demo.mp4"},
        ]
        self.daemon.media_bytes["a_hv_v46"] = (vid_bytes, "video/mp4")

        self.daemon.item_media[("m_v46_hist", "2")] = [
            {"id": "a_hv_exp", "itemId": "2", "kind": "video", "state": "expired",
             "variant": "normal", "reason": "media_expired", "retryable": False},
        ]
        self.daemon.item_media[("m_v46_hist", "3")] = [
            {"id": "a_hv_big", "itemId": "3", "kind": "video", "state": "pending",
             "variant": "normal", "retryable": True, "advertisedByteLength": 600 * 1024 * 1024},
        ]

        hid = self.b.store.history_id("m_v46_hist", "wxid_alice", "88102")
        self.b.store.save_history_sources(
            "wxid_alice",
            wx_msg="m_v46_hist",
            wx_server="88102",
            sources=[{}, {"id": "src_ch_v46", "type": 49, "appMessageType": 51}, {}, {}],
        )
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"
        vid_url = host + payload["items"][0]["mediaUrl"]
        ch_url = host + payload["items"][1]["mediaUrl"]
        exp_url = host + payload["items"][2]["mediaUrl"]
        big_url = host + payload["items"][3]["mediaUrl"]

        self.daemon.item_media_transfers.clear()
        self.daemon.media_transfers.clear()
        self.daemon.content_methods.clear()

        # 1) Embedded chat-history video streams 206, 416, 304, and HEAD with ZERO transfer jobs
        async with self.http.get(vid_url, headers={"Range": "bytes=0-15"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-15/{len(vid_bytes)}")
            self.assertEqual(r.headers.get("ETag"), '"asset-a_hv_v46"')
            self.assertEqual(await r.read(), vid_bytes[:16])
        async with self.http.get(vid_url, headers={"Range": "bytes=99999-"}) as r:
            self.assertEqual(r.status, 416)
        async with self.http.get(vid_url, headers={"If-None-Match": '"asset-a_hv_v46"'}) as r:
            self.assertEqual(r.status, 304)
        async with self.http.head(vid_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Length"), str(len(vid_bytes)))
            self.assertEqual(r.headers.get("Content-Type"), "video/mp4")
            self.assertEqual(await r.read(), b"")
        async with self.http.head(vid_url, headers={"Range": "bytes=0-7"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-7/{len(vid_bytes)}")
            self.assertEqual(r.headers.get("Content-Length"), "8")
            self.assertEqual(await r.read(), b"")
        self.assertEqual(self.daemon.item_media_transfers, [])
        self.assertIn(("HEAD", "a_hv_v46"), self.daemon.content_methods)

        # 2) Channels video streams 206 and HEAD directly via /media/{id}/content with ZERO transfer jobs
        async with self.http.get(ch_url, headers={"Range": "bytes=4-19"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 4-19/{len(ch_bytes)}")
            self.assertEqual(await r.read(), ch_bytes[4:20])
        async with self.http.head(ch_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Length"), str(len(ch_bytes)))
            self.assertEqual(await r.read(), b"")
        self.assertEqual(self.daemon.media_transfers, [])
        self.assertIn(("HEAD", "a_ch_v46"), self.daemon.content_methods)

        # 3) Expired (410) and oversized (413) videos return errors with ZERO transfers
        async with self.http.get(exp_url) as r:
            self.assertEqual(r.status, 410)
            self.assertEqual((await r.json())["code"], "media_expired")
        async with self.http.get(big_url) as r:
            self.assertEqual(r.status, 413)
        self.assertEqual(self.daemon.item_media_transfers, [])

        # 4) media_not_available on uncached asset falls back cleanly to transfer job
        self.daemon.media_content_errors["a_hv_v46"] = (404, "media_not_available")
        try:
            async with self.http.get(vid_url, headers={"Range": "bytes=0-11"}) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(await r.read(), vid_bytes[:12])
        finally:
            self.daemon.media_content_errors.pop("a_hv_v46", None)
        self.assertEqual(len(self.daemon.item_media_transfers), 1)

    async def test_history_media_stream_client_disconnect_connection_error_no_server_error_log(self):
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.b.store.link("wxid_alice", -980002, "Alice")

        vid_bytes = b"0123456789ABCDEF" * 12288  # 192 KiB > 64 KiB StreamWriter drain threshold
        file_bytes = b"FEDCBA9876543210" * 12288

        self.daemon.add_message(
            "m_v46_disconnect", "wxid_alice", "[Chat History] 流式断连测试",
            type_=49, appMessageType=19, sender="wxid_alice", server="88199",
            chatHistory={
                "title": "流式断连测试",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "video", "senderName": "Alice", "title": "stream.mp4",
                     "sentAt": "2026-12-11T10:00:00+08:00"},
                    {"id": "1", "kind": "file", "senderName": "Alice", "title": "archive.bin",
                     "fileExtension": "bin", "advertisedByteLength": len(file_bytes),
                     "sentAt": "2026-12-11T10:01:00+08:00"},
                ],
            },
        )
        self.daemon.item_media[("m_v46_disconnect", "0")] = [
            {"id": "a_hv_disc", "itemId": "0", "kind": "video", "state": "available", "retryable": True,
             "variant": "normal", "actualVariant": "normal", "contentType": "video/mp4",
             "advertisedByteLength": len(vid_bytes), "byteLength": len(vid_bytes), "filename": "stream.mp4"},
        ]
        self.daemon.media_bytes["a_hv_disc"] = (vid_bytes, "video/mp4")

        self.daemon.item_media[("m_v46_disconnect", "1")] = [
            {"id": "a_hf_disc", "itemId": "1", "kind": "file", "state": "available", "retryable": False,
             "variant": "original", "actualVariant": "original", "contentType": "application/octet-stream",
             "advertisedByteLength": len(file_bytes), "byteLength": len(file_bytes), "filename": "archive.bin"},
        ]
        self.daemon.media_bytes["a_hf_disc"] = (file_bytes, "application/octet-stream")

        hid = self.b.store.history_id("m_v46_disconnect", "wxid_alice", "88199")
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()

        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"
        vid_url = host + payload["items"][0]["mediaUrl"]
        file_url = host + payload["items"][1]["fileUrl"]

        # 1) Direct daemon 206 pass-through (_proxy_passthrough_stream in bridge/webapp/media.py)
        with _AiohttpDrainResetProbe() as probe:
            try:
                async with self.http.get(vid_url, headers={"Range": f"bytes=0-{len(vid_bytes) - 1}"}) as r:
                    await r.read()
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR on passthrough: {probe.server_errors}")

        # 2) File-backed StreamResponse in bridge/webapp/history.py (spilled temp file)
        with mock.patch("bridge.wechat.MEDIA_SPILL_BYTES", 1024):
            with _AiohttpDrainResetProbe() as probe:
                try:
                    async with self.http.get(file_url) as r:
                        await r.read()
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR on file stream: {probe.server_errors}")


if __name__ == "__main__":
    unittest.main()
