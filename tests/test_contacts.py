"""Friend requests, /add, /contact and relation-aware search."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from tests.fakes import (
    AVATAR,
    FORUM,
    FakeBot,
    FakeDaemon,
    FakeForumBot,
    FakeUser,
    _button_urls,
    _CallbackEvent,
    tg_event,
)


class ContactsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        await self.make_bridge()

    async def make_bridge(self, **bridge_kw):
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                     BridgeConfig(create_interval_seconds=0, sync_avatar=False, **bridge_kw),
                     Path(self.tmp.name) / "config.toml")
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._remark_poll = 0.0
        self.b._bot_pair_wait = 0.0
        self.b._card_commit_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def fr_event(self, rid, **data):
        await self.b.handle_event({"cursor": "1", "kind": "friend_request.updated",
                                   "data": {"requestId": rid, **data}})

    async def cmd(self, text):
        box = []

        async def reply(msg, **kw):
            box.append((msg, kw))
            return SimpleNamespace(text=msg, kwargs=kw)

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def click(self, buttons, label, *, chat_id: int | None = None, msg_id: int | None = None):
        btn = next(b for row in buttons for b in row if label in b.text)
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") else btn.data, chat_id=chat_id, msg_id=msg_id)
        await self.b.on_bot_callback(cb)
        return cb

    @staticmethod
    def labels(buttons):
        return [[b.text for b in row] for row in buttons or []]

    async def test_incoming_request_pushes_one_card(self):
        self.daemon.add_request("r1", "wxid_new", "New <Friend>", message="你好，我是小王",
                                history=[{"message": "之前的消息", "direction": "incoming", "createdAt": 0}])
        await self.fr_event("r1", source="remote_sync")
        await self.fr_event("r1", source="remote_sync")  # same version: no second card
        self.assertEqual(len(self.b.bot.sent), 1)
        card = self.b.bot.sent[0]
        self.assertEqual(card.chat, 999)
        self.assertIn("新的微信好友请求", card.text)
        self.assertIn("New &lt;Friend&gt;", card.text)
        self.assertIn("wxid_new", card.text)
        self.assertIn("你好，我是小王", card.text)
        self.assertIn("之前的消息", card.text)
        self.assertEqual(self.labels(card.kwargs["buttons"]),
                         [["✅ 通过", "💬 通过并聊天"], ["🔒 通过（仅聊天）", "🗑 删除记录"]])

        self.daemon.requests["r1"]["version"] = "v2"  # a new greeting: shown again
        await self.fr_event("r1", source="remote_sync")
        self.assertEqual(len(self.b.bot.sent), 2)

    async def test_request_events_that_need_no_card(self):
        self.daemon.add_request("out", "wxid_x", "X", direction="outgoing")
        self.daemon.add_request("old", "wxid_o", "Old", attention=False)
        self.daemon.add_request("done", "wxid_d", "Done", actionable=False)
        await self.fr_event("out")
        await self.fr_event("old", source="contact_sync")
        await self.fr_event("done")
        await self.fr_event("missing")
        await self.fr_event("old", operationId="op1", action="accept")
        self.assertEqual(self.b.bot.sent, [])

        await self.b.close()
        self.b.store.db.close()
        await self.make_bridge(friend_requests=False)
        self.daemon.add_request("r1", "wxid_new", "New")
        await self.fr_event("r1")
        self.assertEqual(self.b.bot.sent, [])

    async def test_accept_and_chat_opens_a_group(self):
        self.daemon.add_request("r1", "wxid_new", "New Friend")
        await self.fr_event("r1")
        cb = await self.click(self.b.bot.sent[0].kwargs["buttons"], "通过并聊天")
        method, path, body, key = self.daemon.request_calls[-1]
        self.assertEqual((method, path), ("POST", "contact-requests/r1/accept"))
        self.assertEqual(body, {"expectedVersion": "v1"})
        self.assertTrue(key)
        self.assertEqual(self.b.user.created, ["New Friend"])
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_new"))
        self.assertIn("已通过 <b>New Friend</b>", cb.edits[-1][0])
        self.assertIn("已建立 Telegram 群", cb.edits[-1][0])

        # Pressing it again: already friends, no second accept
        cb2 = await self.click(self.b.bot.sent[0].kwargs["buttons"], "✅ 通过")
        self.assertEqual(len(self.daemon.request_calls), 1)
        self.assertIn("已经是你的微信好友", cb2.edits[-1][0])

    async def test_accept_chats_only_and_failure_keeps_the_card(self):
        self.daemon.add_request("r1", "wxid_new", "New Friend")
        await self.fr_event("r1")
        buttons = self.b.bot.sent[0].kwargs["buttons"]

        self.daemon.contact_op = {"id": "ctop", "state": "failed", "result": {"code": "contact_privacy_unresolved"}}
        cb = await self.click(buttons, "仅聊天")
        self.assertEqual(self.daemon.request_calls[-1][2],
                         {"expectedVersion": "v1",
                          "privacy": {"chatsOnly": True, "hideMyPosts": False, "hideTheirPosts": False}})
        text, kw = cb.edits[-1]
        self.assertIn("操作失败：暂时读不到和 TA 的权限设置", text)
        self.assertIn("New Friend", text)
        self.assertEqual(len(kw["buttons"]), 2)  # can try again

        self.daemon.contact_op = {"id": "ctop", "state": "succeeded"}
        cb = await self.click(buttons, "仅聊天")
        text, kw = cb.edits[-1]
        self.assertIn("已通过 <b>New Friend</b> 的好友请求（仅聊天）", text)
        self.assertIn("发起聊天", kw["buttons"][0][0].text)

    async def test_delete_request_record(self):
        self.daemon.add_request("r1", "wxid_new", "New Friend")
        await self.fr_event("r1")
        cb = await self.click(self.b.bot.sent[0].kwargs["buttons"], "删除记录")
        self.assertEqual(self.daemon.request_calls[-1][:3],
                         ("DELETE", "contact-requests/r1", {"expectedVersion": "v1"}))
        self.assertNotIn("r1", self.daemon.requests)
        self.assertIn("不会拒绝对方", cb.edits[-1][0])

    async def test_requests_command(self):
        text, kw = await self.cmd("/requests")
        self.assertIn("没有待处理的微信好友请求", text)
        self.assertIn("/add", text)

        self.daemon.add_request("s1", "wxid_s", "Sent One", direction="outgoing", actionable=False)
        text, _ = await self.cmd("/requests")
        self.assertIn("等待对方通过", text)
        self.assertIn("Sent One", text)

        self.daemon.add_request("r1", "wxid_a", "Alice", message="hello")
        text, kw = await self.cmd("/requests")  # just one: the card itself
        self.assertIn("微信好友请求", text)
        self.assertEqual(len(kw["buttons"]), 2)

        self.daemon.add_request("r2", "wxid_b", "Bob", message="")
        text, kw = await self.cmd("/requests")
        self.assertIn("待处理的微信好友请求（2）", text)
        self.assertIn("「hello」", text)
        self.assertEqual(self.labels(kw["buttons"]), [["👤 1. Alice"], ["👤 2. Bob"]])
        cb = await self.click(kw["buttons"], "Bob")
        self.assertIn("<b>Bob</b>", cb.edits[-1][0])
        self.assertEqual(len(cb.edits[-1][1]["buttons"]), 2)

        text, _ = await self.cmd("/status")
        self.assertIn("好友请求：2 条待处理", text)

    async def test_add_friend_flow(self):
        text, _ = await self.cmd("/add")
        self.assertIn("用法", text)

        self.daemon.discovery = {"recipientRef": "ref-1", "expiresAt": 0, "source": "wechat_id",
                                 "request": None, "contactId": None}
        text, kw = await self.cmd("/add carol_88 你好 我是同事")
        self.assertEqual(self.daemon.request_calls[-1][1:3], ("search/contacts", {"query": "carol_88"}))
        self.assertIn("carol_88", text)
        self.assertIn("「你好 我是同事」", text)
        self.assertEqual(self.labels(kw["buttons"]), [["📨 发送好友请求", "🔒 发送（仅聊天）"], ["❌ 取消"]])
        cb = await self.click(kw["buttons"], "📨 发送好友请求")
        method, path, body, key = self.daemon.request_calls[-1]
        self.assertEqual((method, path, body),
                         ("POST", "contact-requests", {"recipientRef": "ref-1", "message": "你好 我是同事"}))
        self.assertTrue(key.startswith("fr-send-"))
        self.assertIn("已向 <code>carol_88</code> 发送好友请求", cb.edits[-1][0])

        self.daemon.contact_op = {"id": "ctop", "state": "failed", "result": {"code": "stale_recipient_reference"}}
        cb = await self.click(kw["buttons"], "仅聊天")
        self.assertIn("搜索结果已过期", cb.edits[-1][0])

        self.daemon.discovery = {"recipientRef": None, "contactId": "wxid_carol", "request": None}
        text, kw = await self.cmd("/add carol_88")
        self.assertIn("已经是你的微信好友", text)
        self.assertIn("发起聊天", kw["buttons"][0][0].text)

        self.daemon.discovery = {"recipientRef": None, "contactId": None, "request": None}
        text, kw = await self.cmd("/add carol_88")
        self.assertIn("暂时无法从这里添加", text)
        self.assertIsNone(kw.get("buttons"))

        self.daemon.discovery = (502, "contact_discovery_rejected")
        text, _ = await self.cmd("/add nobody")
        self.assertIn("微信没有找到这个用户", text)

    async def test_contact_card_privacy_and_removal(self):
        self.daemon.add_thread("wxid_bob", "Bob Remark")
        self.daemon.add_contact(
            "wxid_bob", "Bob Remark", alias="bob123", nickname="Bobby", remark="Bob Remark",
            relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": True},
            privacyVersion="p1",
        )
        self.b.store.link("wxid_bob", -600, "Bob Remark")
        await self.b.on_tg_message(tg_event(-600, 10, "/contact"))
        card = self.b.bot.sent[-1]
        self.assertIn("bob123", card.text)
        self.assertIn("昵称：Bobby", card.text)
        self.assertIn("✅ 微信好友", card.text)
        self.assertIn("朋友圈不看 TA", card.text)
        self.assertEqual(self.labels(card.kwargs["buttons"]),
                         [["🔘 聊天、朋友圈等", "⚪ 仅聊天"], ["⬜ 不让 TA 看我", "✅ 不看 TA"],
                          ["🏷 编辑标签"], ["⭐ 设为星标", "🚫 加入黑名单"], ["🔄 刷新", "🗑 删除好友"]])

        # Pressing the option already chosen changes nothing
        calls = len(self.daemon.request_calls)
        cb = await self.click(card.kwargs["buttons"], "聊天、朋友圈等")
        self.assertEqual(len(self.daemon.request_calls), calls)
        self.assertEqual((cb.edits, cb.answers), ([], [("当前已经是这个设置", False)]))

        cb = await self.click(card.kwargs["buttons"], "不让 TA 看我")
        self.assertEqual(self.daemon.request_calls[-1][:3], (
            "PATCH", "contacts/wxid_bob",
            {"expectedVersion": "p1", "privacy": {"chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": True}}))
        text, kw = cb.edits[-1]
        self.assertIn("已更新", text)
        self.assertEqual(kw["buttons"][1][0].text, "✅ 不让 TA 看我")
        self.assertIn("朋友圈互不可见", text)

        # A stale card (old version) gets refreshed with the reason
        cb = await self.click(card.kwargs["buttons"], "仅聊天")
        self.assertIn("权限刚在别处改过", cb.edits[-1][0])

        cb = await self.click(kw["buttons"], "删除好友")
        self.assertIn("确定要删除微信好友", cb.edits[-1][0])
        confirm = await self.click(cb.edits[-1][1]["buttons"], "确认删除")
        self.assertEqual(self.daemon.request_calls[-1][:2], ("DELETE", "contacts/wxid_bob"))
        self.assertIn("已删除微信好友 <b>Bob Remark</b>", confirm.edits[-1][0])
        self.assertEqual(self.b.store.thread_for_chat(-600), "wxid_bob")  # binding kept

        # Groups have no friend profile
        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.b.store.link("9@chatroom", -601, "Team")
        await self.b.on_tg_message(tg_event(-601, 11, "/info"))
        self.assertIn("这是微信群聊", self.b.bot.sent[-1].text)

    async def test_contact_card_reads_privacy_from_contact_and_refreshes_remark(self):
        self.daemon.add_thread("wxid_amy", "Amy Nick")
        self.daemon.add_contact("wxid_amy", "Amy Nick", nickname="Amy Nick", remark=None, relation="friend",
                                privacy={"chatsOnly": True, "hideMyPosts": False, "hideTheirPosts": False},
                                privacyVersion="v28")
        self.b.store.link("wxid_amy", -610, "Amy Nick")
        self.assertEqual(await self.b._contact_names("wxid_amy"), ("", "Amy Nick"))
        await self.b.on_tg_message(tg_event(-610, 10, "/contact"))
        card = self.b.bot.sent[-1]
        self.assertNotIn("备注", card.text)
        # Chats-only: WeChat has no moments settings then, so neither does the card
        self.assertEqual(self.labels(card.kwargs["buttons"]),
                         [["⚪ 聊天、朋友圈等", "🔘 仅聊天"], ["🏷 编辑标签"],
                          ["⭐ 设为星标", "🚫 加入黑名单"], ["🔄 刷新", "🗑 删除好友"]])
        self.assertIn("仅聊天（互相看不到朋友圈）", card.text)
        self.assertNotIn("权限暂时读不到", card.text)

        cb = await self.click(card.kwargs["buttons"], "聊天、朋友圈等")
        self.assertEqual(self.daemon.request_calls[-1][2], {
            "expectedVersion": "v28", "privacy": {"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False}})

        # 🔄 asks WeChat for the latest details, so a remark missing from the saved profile shows up
        self.daemon.contacts["wxid_amy"].update(remark="艾米", displayName="艾米")
        cb = await self.click(card.kwargs["buttons"], "刷新")
        self.assertIn(("POST", "contacts/wxid_amy/refresh"), [c[:2] for c in self.daemon.request_calls])
        self.assertIn("备注：艾米", cb.edits[-1][0])
        self.assertEqual(await self.b._contact_names("wxid_amy"), ("艾米", "Amy Nick"))

        # A friend whose privacy can't be edited says why
        self.daemon.add_contact("wxid_svc", "Svc", relation="friend", privacy=None, privacyVersion=None,
                                privacyUnavailable="ordinary_contact_required")
        self.daemon.add_thread("wxid_svc", "Svc")
        self.b.store.link("wxid_svc", -611, "Svc")
        await self.b.on_tg_message(tg_event(-611, 11, "/contact"))
        self.assertIn("这类联系人不支持设置朋友圈权限", self.b.bot.sent[-1].text)

    async def test_remark_command_sets_and_clears_the_remark(self):
        self.b._remark_poll = 0
        self.b._cmd_notice_ttl = 0.01
        self.daemon.add_thread("wxid_cat", "Cat Nick")
        self.daemon.add_contact("wxid_cat", "Cat Nick", nickname="Cat Nick", remark=None, relation="friend",
                                privacyVersion="v1")
        self.b.store.link("wxid_cat", -620, "Cat Nick")
        await self.b._contact_names("wxid_cat")  # a cached name that must not outlive the change

        await self.b.on_tg_message(tg_event(-620, 10, "/remark"))
        inspect_reply = self.b.bot.sent[-1]
        self.assertIn("当前没有备注", inspect_reply.text)
        self.assertEqual(self.daemon.request_calls, [])
        self.assertNotIn(10, self.b.user.deleted)

        await self.b.on_tg_message(tg_event(-620, 11, "/remark 小猫"))
        method, path, body, key = self.daemon.request_calls[-1]
        self.assertEqual((method, path, body), ("PATCH", "contacts/wxid_cat", {"expectedVersion": "v1", "remark": "小猫"}))
        self.assertTrue(key)
        set_reply = self.b.bot.sent[-1]
        self.assertIn("已把备注改为 <b>小猫</b>", set_reply.text)
        self.assertIn(11, self.b.user.deleted)
        self.assertEqual(self.b.user.titles[-1][1], "小猫")  # the Telegram title follows
        self.assertIn(self.b.user.service_msg_ids[-1], self.b.user.deleted)
        self.assertEqual(self.b._link_title("wxid_cat"), "小猫")
        self.assertEqual(await self.b._contact_names("wxid_cat"), ("小猫", "Cat Nick"))

        await self.b.on_tg_message(tg_event(-620, 12, "/remark 小猫"))
        unchanged_reply = self.b.bot.sent[-1]
        self.assertIn("备注没有变化", unchanged_reply.text)
        self.assertIn(12, self.b.user.deleted)

        await self.b.on_tg_message(tg_event(-620, 13, "/remark -"))
        self.assertEqual(self.daemon.request_calls[-1][2], {"expectedVersion": "v1", "remark": None})
        clear_reply = self.b.bot.sent[-1]
        self.assertIn("已清除备注", clear_reply.text)
        self.assertIn(13, self.b.user.deleted)
        self.assertEqual(self.b._link_title("wxid_cat"), "Cat Nick")

        await asyncio.sleep(0.05)
        self.assertNotIn(inspect_reply.id, self.b.bot.deleted)
        self.assertIn(set_reply.id, self.b.bot.deleted)
        self.assertIn(unchanged_reply.id, self.b.bot.deleted)
        self.assertIn(clear_reply.id, self.b.bot.deleted)

        # Missing privacyVersion on a contact fails cleanly; WeCom external groups are rejected without touching contacts API
        self.daemon.contacts["wxid_cat"].pop("privacyVersion")
        await self.b.on_tg_message(tg_event(-620, 14, "/remark 喵"))
        err_reply = self.b.bot.sent[-1]
        self.assertIn("读不到资料版本", err_reply.text)
        self.assertNotIn(14, self.b.user.deleted)
        self.daemon.add_thread("8@im.chatroom", "WeCom Team", kind="group")
        self.b.store.link("8@im.chatroom", -621, "👥 WeCom Team")
        calls_before = len(self.daemon.request_calls)
        await self.b.on_tg_message(tg_event(-621, 15, "/remark 喵"))
        wecom_err = self.b.bot.sent[-1]
        self.assertIn("只支持普通微信群", wecom_err.text)
        self.assertEqual(len(self.daemon.request_calls), calls_before)
        self.assertNotIn(15, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(err_reply.id, self.b.bot.deleted)
        self.assertNotIn(wecom_err.id, self.b.bot.deleted)

    async def test_syncnames_pulls_the_catalog_without_renaming_chats(self):
        self.daemon.add_thread("wxid_dan", "Dan Nick")
        self.daemon.add_contact("wxid_dan", "Dan Nick", nickname="Dan Nick", remark=None, relation="friend")
        self.daemon.add_thread("wxid_eve", "Eve")
        self.daemon.add_contact("wxid_eve", "Eve", nickname="Eve", remark=None, relation="friend")
        self.b.store.link("wxid_dan", -630, "Dan Nick")
        self.b.store.link("wxid_eve", -631, "Eve")
        self.assertEqual(await self.b._contact_names("wxid_dan"), ("", "Dan Nick"))
        # The first round stops part-way (10 pages / 2 minutes); the next one resumes and finishes
        self.daemon.sync_rounds = [{"complete": False, "resumeAvailable": True},
                                   {"complete": True, "resumeAvailable": False, "failedItems": ["wxid_x"]}]
        self.daemon.sync_remarks = {"wxid_dan": "阿丹"}

        text, _ = await self.cmd("/syncnames")
        self.assertEqual(self.daemon.contact_syncs, 2)
        self.assertIn("已从微信重新同步", text)
        self.assertIn("有 1 个联系人这次没拉到", text)
        # Titles are only listed, never edited: renaming many chats at once hits Telegram's flood limits
        self.assertIn("以下 1 个群的标题与微信不一致", text)
        self.assertIn("• Dan Nick → <b>阿丹</b>", text)
        self.assertEqual(self.b.user.titles, [])
        self.assertEqual(self.b._link_title("wxid_dan"), "Dan Nick")
        self.assertEqual(await self.b._contact_names("wxid_dan"), ("阿丹", "Dan Nick"))

        # The daemon's contact.updated events for the sync don't rename either
        await self.b.handle_event({
            "cursor": "9", "kind": "contact.updated",
            "data": {"contactId": "wxid_dan", "origin": "contact_sync", "source": "remote_sync"},
        })
        self.assertEqual(self.b.user.titles, [])

        # Once things are quiet again, a real remark change is followed as before
        self.b._names_quiet_until = 0
        await self.b.handle_event({
            "cursor": "10", "kind": "contact.updated",
            "data": {"contactId": "wxid_dan", "origin": "live", "source": "remote_sync"},
        })
        self.assertEqual(self.b.user.titles, [(630, "阿丹")])

        # Nothing left to resume counts as done; titles already match
        self.daemon.sync_rounds = [{"complete": False, "resumeAvailable": False}]
        text, _ = await self.cmd("/syncnames")
        self.assertIn("已从微信重新同步", text)
        self.assertIn("群标题都已是最新", text)

        # v4.4.0 (#1179): unreadableCount is surfaced distinctly in /syncnames summary
        self.daemon.sync_rounds = [
            {"complete": False, "resumeAvailable": False, "failedItems": 3, "unreadableCount": 2,
             "reason": "unreadable_contact_records"},
        ]
        text_mixed, _ = await self.cmd("/syncnames")
        self.assertIn("有 3 个联系人这次没拉到（其中 2 个记录暂时无法解析）", text_mixed)

        self.daemon.sync_rounds = [
            {"complete": False, "resumeAvailable": False, "failedItems": 2, "unreadableCount": 2,
             "reason": "contact_record_unreadable"},
        ]
        text_all, _ = await self.cmd("/syncnames")
        self.assertIn("有 2 个联系人记录当前版本暂时无法解析", text_all)

        from bridge.contacts import friendly
        self.assertIn("正在同步写入", friendly("profile_busy"))
        self.assertIn("暂时无法解析", friendly("unreadable_contact_records"))

    async def test_search_includes_non_friends(self):
        self.daemon.add_contact("wxid_f", "Zed Friend")
        self.daemon.add_contact("wxid_n", "Zed Stranger", relation="non_contact")
        text, _ = await self.cmd("/find Zed")
        self.assertEqual(self.daemon.contact_searches[-1]["relation"], "all")
        self.assertIn("Zed Stranger</b>（非好友）", text)
        self.assertLess(text.index("Zed Friend"), text.index("Zed Stranger"))

    async def test_follows_wechat_renames(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -600, "Bob")
        await self.b.handle_event({
            "cursor": "1", "kind": "contact.updated",
            "data": {"contactId": "wxid_bob", "origin": "live", "source": "remote_sync"},
        })
        self.assertEqual(self.b.user.titles, [])  # nothing changed

        self.daemon.threads["wxid_bob"]["displayName"] = "Bob Boss"
        await self.b.handle_event({
            "cursor": "2", "kind": "contact.updated",
            "data": {"contactId": "wxid_bob", "origin": "live", "source": "remote_sync"},
        })
        self.assertEqual(self.b.user.titles, [(600, "Bob Boss")])
        await self.b.handle_event({
            "cursor": "3", "kind": "contact.updated",
            "data": {"contactId": "wxid_bob", "origin": "lookup"},
        })
        self.assertEqual(len(self.b.user.titles), 1)

        # Nullable contactId on contact.updated is ignored safely
        await self.b.handle_event({"cursor": "3c", "kind": "contact.updated", "data": {"contactId": None}})

        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.b.store.link("9@chatroom", -601, "👥 Team")
        self.daemon.threads["9@chatroom"]["displayName"] = "Team 2"
        await self.b.handle_event({"cursor": "4", "kind": "group.updated", "data": {"groupId": "9@chatroom"}})
        self.assertEqual(self.b.user.titles[-1], (601, "👥 Team 2"))
        await self.b.handle_event({"cursor": "5", "kind": "contact.updated", "data": {"contactId": "wxid_unbound"}})
        self.assertEqual(len(self.b.user.titles), 2)

    async def test_auto_rename_can_be_turned_off(self):
        await self.b.close()
        self.b.store.db.close()
        await self.make_bridge(auto_rename=False)
        self.daemon.add_thread("wxid_bob", "Bob Boss")
        self.b.store.link("wxid_bob", -600, "Bob")
        await self.b.handle_event({"cursor": "1", "kind": "contact.updated", "data": {"contactId": "wxid_bob"}})
        self.assertEqual(self.b.user.titles, [])

    async def test_contact_buttons_need_wechat_login(self):
        self.daemon.add_request("r1", "wxid_new", "New Friend")
        await self.fr_event("r1")
        self.b.wx_ready = False
        btn = self.b.bot.sent[0].kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") else btn.data)
        await self.b.on_bot_callback(cb)
        self.assertEqual(cb.answers, [("微信还没有登录，请先 /wxlogin", True)])
        self.assertEqual(self.daemon.request_calls, [])

    async def test_incoming_contact_card_avatar_and_one_click_add_friend(self):
        self.daemon.add_thread("9@chatroom", "Project Room", kind="group")
        self.b.store.link("9@chatroom", -701, "👥 Project Room")
        self.daemon.add_message(
            "m_card_1", "9@chatroom", body="[Shared contact]\nCarol", type_=42,
            sender="wxid_alice", server="5001", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Carol",
                "alias": "carol_wx",
                "region": "深圳",
                "avatarAvailable": True,
                "recipientRef": "sealed-ref-initial",
            },
        )
        self.daemon.card_avatars["m_card_1"] = (AVATAR, "image/png")

        from unittest import mock
        from tests.fakes import _png
        fake_card = _png(800, 220, (255, 255, 255))
        with mock.patch("bridge.cards.render_contact_card", return_value=fake_card) as card_mock:
            await self.b.handle_event({
                "cursor": "20", "kind": "message.committed",
                "data": {"messageId": "m_card_1", "threadId": "9@chatroom", "origin": "live", "direction": "incoming"},
            })
        card_mock.assert_called_once()
        self.assertEqual(card_mock.call_args.kwargs["nickname"], "Carol")
        self.assertEqual(card_mock.call_args.kwargs["alias"], "carol_wx")
        self.assertEqual(card_mock.call_args.kwargs["region"], "深圳")
        self.assertEqual(card_mock.call_args.kwargs["avatar_bytes"], AVATAR)
        self.assertEqual(self.daemon.card_avatar_requests, ["m_card_1"])
        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        self.assertEqual(sent.file.name, "contact-card.png")
        self.assertEqual(sent.file.getvalue(), fake_card)
        caption = sent.kwargs["caption"]
        self.assertIn("<b>Alice in group</b>：", caption)
        self.assertIn("微信号：<code>carol_wx</code>", caption)
        self.assertNotIn("🪪 <b>个人名片</b>", caption)
        self.assertEqual(self.labels(sent.kwargs["buttons"]), [["➕ 添加微信好友"]])

        # Non-owner cannot trigger friend request
        btn = sent.kwargs["buttons"][0][0]
        btn_data = btn.type.data if hasattr(btn, "type") else btn.data
        stranger_cb = _CallbackEvent(12345, btn_data, chat_id=-701, msg_id=sent.id)
        await self.b.on_bot_callback(stranger_cb)
        self.assertEqual(stranger_cb.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(self.daemon.request_calls, [])

        # Simulate restart / evicted in-memory token AND rotated fresh recipientRef on GET /messages/{id}
        self.b._card_add_tokens.clear()
        self.daemon.messages["m_card_1"]["summary"]["recipientRef"] = "sealed-ref-fresh"

        # Transient failure keeps button intact and alerts user
        self.daemon.contact_op = {"id": "ctop", "state": "failed", "result": {"code": "stale_recipient_reference"}}
        fail_cb = _CallbackEvent(999, btn_data, chat_id=-701, msg_id=sent.id)
        await self.b.on_bot_callback(fail_cb)
        self.assertEqual(fail_cb.edits, [])
        self.assertTrue(fail_cb.answers[-1][1])
        self.assertIn("凭证已过期", fail_cb.answers[-1][0])

        # Retry succeeds with freshly minted recipientRef and updates ONLY buttons (text=None preserves photo caption)
        self.daemon.contact_op = {"id": "ctop", "state": "succeeded"}
        self.daemon.messages["m_card_1"]["summary"]["recipientRef"] = "sealed-ref-retry"
        ok_cb = _CallbackEvent(999, btn_data, chat_id=-701, msg_id=sent.id)
        await self.b.on_bot_callback(ok_cb)
        method, path, body, key = self.daemon.request_calls[-1]
        self.assertEqual((method, path, body),
                         ("POST", "contact-requests", {"recipientRef": "sealed-ref-retry", "message": ""}))
        self.assertTrue(key.startswith("cc-add-"))
        self.assertIn("已向 Carol 发送微信好友请求", ok_cb.answers[-1][0])
        self.assertIsNone(ok_cb.edits[-1][0])
        new_buttons = ok_cb.edits[-1][1]["buttons"]
        self.assertEqual(self.labels(new_buttons), [["📨 已发送好友请求"]])

        # Tapping the settled button does not send another request
        calls_before = len(self.daemon.request_calls)
        again_cb = await self.click(new_buttons, "已发送好友请求")
        self.assertEqual(len(self.daemon.request_calls), calls_before)
        self.assertIn("已发送过好友请求", again_cb.answers[-1][0])

    async def test_contact_card_avatar_fallback_and_already_friend_state(self):
        import io
        from PIL import Image
        from bridge import cards

        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -702, "Alice")
        # 1) avatarAvailable=True but card-avatar returns 404 -> renders horizontal PNG card with default silhouette
        self.daemon.add_message(
            "m_card_noav", "wxid_alice", body="[Shared contact]\nDave", type_=42,
            sender="wxid_alice", server="5002", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Dave",
                "avatarAvailable": True,
                "recipientRef": "ref-dave",
            },
        )
        await self.b.handle_event({
            "cursor": "21", "kind": "message.committed",
            "data": {"messageId": "m_card_noav", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        self.assertEqual(sent.file.name, "contact-card.png")
        with Image.open(io.BytesIO(sent.file.getvalue())) as im_noav:
            self.assertEqual(im_noav.width, cards.CARD_WIDTH)
        self.assertEqual(self.labels(sent.kwargs["buttons"]), [["➕ 添加微信好友"]])

        # Before clicking, Dave already became our WeChat friend on the phone -> switches button to open chat
        self.daemon.messages["m_card_noav"]["summary"]["contactId"] = "wxid_dave"
        self.daemon.messages["m_card_noav"]["summary"].pop("recipientRef", None)
        cb = await self.click(sent.kwargs["buttons"], "添加微信好友")
        self.assertEqual(self.daemon.request_calls, [])
        self.assertIn("已经是你的微信好友", cb.answers[-1][0])
        self.assertIn("发起聊天", cb.edits[-1][1]["buttons"][0][0].text)

        # 2) Existing friend card shared in chat shows "发起聊天" / "打开聊天" button directly
        self.daemon.add_contact("wxid_bob", "陈示例", nickname="星河·示例号", remark="陈示例", relation="friend")
        self.daemon.add_message(
            "m_card_friend", "wxid_alice", body="[Shared contact]\n星河·示例号", type_=42,
            sender="wxid_alice", server="5002b", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "星河·示例号",
                "alias": "demo_chen_01",
                "region": "上海",
                "contactId": "wxid_bob",
            },
        )
        await self.b.handle_event({
            "cursor": "21b", "kind": "message.committed",
            "data": {"messageId": "m_card_friend", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        friend_sent = self.b.bot.sent[-1]
        self.assertIn("发起聊天", friend_sent.kwargs["buttons"][0][0].text)

        # 3) Text-only mode (`link_card_images = False`) falls back to structured blockquote card; self card has no button
        self.b.cfg.bridge.link_card_images = False
        self.daemon.add_message(
            "m_card_self", "wxid_alice", body="[Shared contact]\nMe", type_=42,
            sender="wxid_alice", server="5003", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Me",
                "isSelf": True,
                "contactId": "wxid_me",
            },
        )
        await self.b.handle_event({
            "cursor": "22", "kind": "message.committed",
            "data": {"messageId": "m_card_self", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self_sent = self.b.bot.sent[-1]
        self.assertIsNone(self_sent.file)
        self.assertIn("🪪 <b>个人名片</b> · 本人", self_sent.text)
        self.assertIn("<blockquote><b>Me</b></blockquote>", self_sent.text)
        self.assertIsNone(self_sent.kwargs.get("buttons"))

    async def test_card_command_sends_self_friend_and_oa_cards_with_echo_suppression(self):
        from unittest import mock
        from tests.fakes import _png

        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.daemon.add_contact(
            "wxid_bob", "Bob Remark", nickname="Bobby", remark="Bob Remark",
            alias="bob_wx", region="上海", relation="friend",
        )
        self.daemon.add_contact("gh_news", "Tech News", relation="friend",
                                classification={"category": "business"})
        self.daemon.add_contact("wxid_stranger", "Stranger", relation="non_contact")
        self.daemon.add_contact("u1@openim", "WeCom User", relation="friend")
        self.b.store.link("9@chatroom", -710, "👥 Team")
        self.b.store.link("wxid_bob", -720, "Bob Remark")
        self.b.user.invite_links[-720] = "https://t.me/+bob720"

        # Simulate concurrent Telegram UpdateNewMessage self-echo when self.user sends the card
        async def echo_user_send(sent_obj):
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, sent_obj.message,
                media=sent_obj.media, media_uid=sent_obj._media_uid,
            ))
        self.b.user.on_send = echo_user_send

        # Ubuntu CI runners have no CJK system fonts, so mock PNG contact-card rendering here
        # (real font & no-CJK fallback rendering is tested directly in test_stickers_cards.py).
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))):
            # 1) /card me -> sends contact card as self.user, deletes /card me, no bot "已发送" message, suppresses WeChat echo
            bot_count_before = len(self.b.bot.sent)
            await self.b.on_tg_message(tg_event(-710, 5000, "/card me"))
            body, key = self.daemon.sends[-1]
            self.assertEqual(body, {"kind": "contact_card", "threadId": "9@chatroom", "contactId": "self"})
            self.assertTrue(key.startswith("tg-card-"))
            self.assertEqual(len(self.daemon.sends), 1)
            self.assertEqual(len(self.b.bot.sent), bot_count_before)
            self.assertIn(5000, self.b.user.deleted)
            self.assertEqual(self.b.user.sent[-1].chat, -710)
            self.assertEqual(self.b.user.sent[-1].file.name, "contact-card.png")
            sent_count_before = len(self.b.bot.sent)

            # Outgoing echo with matching serverId ("901") is dropped, not echoed back to Telegram
            self.daemon.add_message(
                "m_echo_1", "9@chatroom", body="[Shared contact]\nMe", type_=42,
                direction="outgoing", sender="wxid_me", server="901", createdAt="2099-01-01T00:00:00+00:00",
                summary={"kind": "contact_card", "cardKind": "personal", "nickname": "Me", "isSelf": True},
            )
            await self.b.handle_event({
                "cursor": "30", "kind": "message.committed",
                "data": {"messageId": "m_echo_1", "threadId": "9@chatroom", "origin": "local_send", "direction": "outgoing"},
            })
            self.assertEqual(len(self.b.bot.sent), sent_count_before)

            # 2) Direct /sharecard wxid_bob -> deletes /sharecard, sends card as self.user with alias + jump link,
            #    maps the user card message for /recall, and does not loop back to WeChat!
            self.b.user.ops.clear()
            sends_before = len(self.daemon.sends)
            await self.b.on_tg_message(tg_event(-710, 5001, "/sharecard wxid_bob"))
            self.assertEqual(len(self.daemon.sends), sends_before + 1)
            self.assertEqual(self.daemon.sends[-1][0],
                             {"kind": "contact_card", "threadId": "9@chatroom", "contactId": "wxid_bob"})
            self.assertEqual(len(self.b.bot.sent), bot_count_before)
            self.assertIn(5001, self.b.user.deleted)
            self.assertEqual([op for op, _ in self.b.user.ops], ["delete_messages", "send_file"])
            bob_card = self.b.user.sent[-1]
            self.assertEqual(bob_card.file.name, "contact-card.png")
            self.assertIn("微信号：<code>bob_wx</code>", bob_card.kwargs["caption"])
            self.assertIn('href="https://t.me/+bob720"', bob_card.kwargs["caption"])
            self.assertNotIn("手机端", bob_card.kwargs["caption"])
            self.assertIsNotNone(self.b.store.wx_for_tg(-710, bob_card.id))

            # 3) /card (no args) -> picker includes self + friend + OA, excludes WeCom & non_contact;
            #    clicking an item deletes BOTH /card and the bot picker message, then sends card as self.user
            await self.b.on_tg_message(tg_event(-710, 5002, "/card"))
            picker = self.b.bot.sent[-1]
            flat_labels = [lbl for row in self.labels(picker.kwargs["buttons"]) for lbl in row]
            self.assertTrue(any("发送我的名片" in lbl for lbl in flat_labels))
            self.assertTrue(any("Bob Remark" in lbl for lbl in flat_labels))
            self.assertTrue(any("Tech News" in lbl for lbl in flat_labels))
            self.assertFalse(any("Stranger" in lbl for lbl in flat_labels))
            self.assertFalse(any("WeCom User" in lbl for lbl in flat_labels))

            cb = await self.click(picker.kwargs["buttons"], "Tech News", chat_id=-710, msg_id=picker.id)
            self.assertEqual(self.daemon.sends[-1][0],
                             {"kind": "contact_card", "threadId": "9@chatroom", "contactId": "gh_news"})
            self.assertEqual(cb.edits, [])
            self.assertIn(5002, self.b.user.deleted)
            self.assertIn(picker.id, self.b.bot.deleted)
            self.assertEqual(self.b.user.sent[-1].file.name, "contact-card.png")

            # 4) /card <keyword> single match -> confirmation button -> deletes BOTH /card and confirm message,
            #    then posts card as self.user
            await self.b.on_tg_message(tg_event(-710, 5003, "/card Bob"))
            confirm_msg = self.b.bot.sent[-1]
            self.assertIn("确认向当前会话发送 <b>Bob Remark</b>", confirm_msg.text)
            cb2 = await self.click(confirm_msg.kwargs["buttons"], "发送 Bob Remark", chat_id=-710, msg_id=confirm_msg.id)
            self.assertEqual(self.daemon.sends[-1][0],
                             {"kind": "contact_card", "threadId": "9@chatroom", "contactId": "wxid_bob"})
            self.assertEqual(cb2.edits, [])
            self.assertIn(5003, self.b.user.deleted)
            self.assertIn(confirm_msg.id, self.b.bot.deleted)
            self.assertEqual(self.b.user.sent[-1].file.name, "contact-card.png")
            self.assertIn("微信号：<code>bob_wx</code>", self.b.user.sent[-1].kwargs["caption"])

            # 5) Text-only mode (`link_card_images = False`) falls back to blockquote text card sent as self.user
            self.b.cfg.bridge.link_card_images = False
            try:
                await self.b.on_tg_message(tg_event(-710, 5006, "/card wxid_bob"))
                self.assertIn(5006, self.b.user.deleted)
                text_card = self.b.user.sent[-1]
                self.assertIsNone(text_card.file)
                self.assertIn("个人名片", text_card.text)
                self.assertIn("Bobby", text_card.text)
                self.assertIn('href="https://t.me/+bob720"', text_card.text)
            finally:
                self.b.cfg.bridge.link_card_images = True

        # 6) Unsupported targets & send errors (must NOT delete /card on failure) & private guidance
        await self.b.on_tg_message(tg_event(-710, 5004, "/card u1@openim"))
        self.assertIn("不支持群聊或企业微信联系人", self.b.bot.sent[-1].text)
        self.assertNotIn(5004, self.b.user.deleted)

        self.daemon.send_error = (400, "invalid_request")
        await self.b.on_tg_message(tg_event(-710, 5005, "/card me"))
        self.assertIn("invalid_request", self.b.bot.sent[-1].text)
        self.assertNotIn(5005, self.b.user.deleted)
        self.daemon.send_error = None

        priv_text, _ = await self.cmd("/card")
        self.assertIn("/card [关键词 | me]", priv_text)

    async def test_contact_card_open_chat_jumps_directly_for_basic_supergroup_and_topic(self):
        from telethon import types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -702, "Alice")

        # 1) Basic group with an existing primary invite link -> reuses it without calling ExportChatInviteRequest
        self.daemon.add_contact("wxid_demo_chen", "陈示例", nickname="星河·示例号", remark="陈示例", relation="friend")
        self.b.store.link("wxid_demo_chen", -705, "陈示例")
        self.b.user.invite_links[-705] = "https://t.me/+existing705"
        self.daemon.add_message(
            "m_card_existing", "wxid_alice", body="[Shared contact]\n星河·示例号", type_=42,
            sender="wxid_alice", server="6001", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card", "cardKind": "personal", "nickname": "星河·示例号",
                "alias": "demo_chen_01", "region": "上海", "contactId": "wxid_demo_chen",
            },
        )
        await self.b.handle_event({
            "cursor": "40", "kind": "message.committed",
            "data": {"messageId": "m_card_existing", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        sent_existing = self.b.bot.sent[-1]
        self.assertEqual(self.labels(sent_existing.kwargs["buttons"]), [["💬 打开聊天"]])
        self.assertEqual(_button_urls(sent_existing), ["https://t.me/+existing705"])
        self.assertEqual(self.b.user.exported_invites, [])
        self.assertEqual(self.b.user.full_chat_calls, [-705])

        # Second card for same basic group hits in-memory cache (no second Telegram API call)
        self.daemon.add_message(
            "m_card_cached", "wxid_alice", body="[Shared contact]\n星河·示例号", type_=42,
            sender="wxid_alice", server="6002", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "星河·示例号", "contactId": "wxid_demo_chen"},
        )
        await self.b.handle_event({
            "cursor": "41", "kind": "message.committed",
            "data": {"messageId": "m_card_cached", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/+existing705"])
        self.assertEqual(self.b.user.full_chat_calls, [-705])

        # 2) Basic group with no primary invite link yet -> exports once and caches
        self.daemon.add_contact("wxid_newgrp", "小李", relation="friend")
        self.b.store.link("wxid_newgrp", -706, "小李")
        self.daemon.add_message(
            "m_card_export", "wxid_alice", body="[Shared contact]\n小李", type_=42,
            sender="wxid_alice", server="6003", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "小李", "contactId": "wxid_newgrp"},
        )
        await self.b.handle_event({
            "cursor": "42", "kind": "message.committed",
            "data": {"messageId": "m_card_export", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/+inv_706_1"])
        self.assertEqual(self.b.user.exported_invites, [-706])

        # 3) Migrating basic group -706 to supergroup -1001234567890 invalidates invite cache and uses t.me/c/<id>/<msg>
        self.b.store.map_message(-706, "bot", 88, "wxid_newgrp", "wx_m88", "s88")
        migrate_upd = types.UpdateNewMessage(
            message=types.MessageService(
                id=99, peer_id=types.PeerChat(706), date=None,
                action=types.MessageActionChatMigrateTo(channel_id=1234567890),
            ),
            pts=1, pts_count=1,
        )
        await self.b.on_raw_update(migrate_upd)
        self.daemon.add_message(
            "m_card_super", "wxid_alice", body="[Shared contact]\n小李", type_=42,
            sender="wxid_alice", server="6004", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "小李", "contactId": "wxid_newgrp"},
        )
        await self.b.handle_event({
            "cursor": "43", "kind": "message.committed",
            "data": {"messageId": "m_card_super", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/c/1234567890/88"])

        # 4) Standalone supergroup with no msgmap entries yet falls back to invite link, or /1 if invite unavailable
        self.daemon.add_contact("wxid_super_empty", "EmptySG", relation="friend")
        self.b.store.link("wxid_super_empty", -1002223334445, "EmptySG")
        self.b.user.invite_errors[-1002223334445] = RuntimeError("no invite right")
        self.daemon.add_message(
            "m_card_sg_empty", "wxid_alice", body="[Shared contact]\nEmptySG", type_=42,
            sender="wxid_alice", server="6005", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "EmptySG", "contactId": "wxid_super_empty"},
        )
        await self.b.handle_event({
            "cursor": "44", "kind": "message.committed",
            "data": {"messageId": "m_card_sg_empty", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/c/2223334445/1"])

        # 5) Forum topics mode: links directly to t.me/c/<forum>/<topic> and t.me/c/<forum>/<topic>/<last_msg>
        await self.b.close()
        self.b.store.db.close()
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(mode="topics", forum_chat=FORUM, create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "topics.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=None, bot_client=FakeForumBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()

        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link_topic("wxid_alice", FORUM, 10010, "Alice")
        self.b.store.link_topic("wxid_demo_chen", FORUM, 10020, "陈示例")
        self.daemon.add_message(
            "m_topic_card1", "wxid_alice", body="[Shared contact]\n陈示例", type_=42,
            sender="wxid_alice", server="6010", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "陈示例", "contactId": "wxid_demo_chen"},
        )
        await self.b.handle_event({
            "cursor": "45", "kind": "message.committed",
            "data": {"messageId": "m_topic_card1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/c/9000000001/10020"])

        self.b.store.map_message(FORUM, "bot", 10088, "wxid_demo_chen", "wx_m88", "s88")
        self.daemon.add_message(
            "m_topic_card2", "wxid_alice", body="[Shared contact]\n陈示例", type_=42,
            sender="wxid_alice", server="6011", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "陈示例", "contactId": "wxid_demo_chen"},
        )
        await self.b.handle_event({
            "cursor": "46", "kind": "message.committed",
            "data": {"messageId": "m_topic_card2", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(_button_urls(self.b.bot.sent[-1]), ["https://t.me/c/9000000001/10020/10088"])

    async def test_contact_card_open_chat_preserves_caption_on_create_and_fallback(self):
        from telethon import errors

        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -702, "Alice")

        # 1) Unlinked friend card -> tapping "发起聊天（建群）" creates group, preserves caption (text=None edit),
        #    and swaps button in place to a direct-jump URL button.
        self.daemon.add_contact("wxid_bob", "陈示例", nickname="星河", remark="陈示例", relation="friend")
        self.daemon.add_thread("wxid_bob", "陈示例")
        self.daemon.add_message(
            "m_card_create", "wxid_alice", body="[Shared contact]\n星河", type_=42,
            sender="wxid_alice", server="6101", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "星河", "contactId": "wxid_bob"},
        )
        await self.b.handle_event({
            "cursor": "50", "kind": "message.committed",
            "data": {"messageId": "m_card_create", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        card_msg = self.b.bot.sent[-1]
        self.assertIn("发起聊天", card_msg.kwargs["buttons"][0][0].text)
        cb = await self.click(card_msg.kwargs["buttons"], "发起聊天")
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_bob"))
        # Caption must NOT be overwritten: edit() called with text=None and buttons only
        self.assertEqual(len(cb.edits), 1)
        self.assertIsNone(cb.edits[0][0])
        new_btn = cb.edits[0][1]["buttons"][0][0]
        self.assertEqual(new_btn.text, "💬 打开聊天")
        new_url = getattr(getattr(new_btn, "type", None), "url", None) or getattr(new_btn, "url", None)
        self.assertEqual(new_url, "https://t.me/+inv_501_1")

        # 2) Already-linked basic group where invite export fails -> falls back to inline button;
        #    clicking must NOT overwrite caption, and alerts the user instead.
        self.daemon.add_contact("wxid_noperm", "NoPerm", relation="friend")
        self.b.store.link("wxid_noperm", -709, "NoPerm")
        self.b.user.invite_errors[-709] = errors.ChatAdminRequiredError(request=None)
        self.daemon.add_message(
            "m_card_noperm", "wxid_alice", body="[Shared contact]\nNoPerm", type_=42,
            sender="wxid_alice", server="6102", createdAt="2099-01-01T00:00:00+00:00",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "NoPerm", "contactId": "wxid_noperm"},
        )
        await self.b.handle_event({
            "cursor": "51", "kind": "message.committed",
            "data": {"messageId": "m_card_noperm", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        noperm_msg = self.b.bot.sent[-1]
        self.assertEqual(_button_urls(noperm_msg), [])
        self.assertEqual(self.labels(noperm_msg.kwargs["buttons"]), [["💬 打开聊天"]])
        cb_fail = await self.click(noperm_msg.kwargs["buttons"], "打开聊天")
        self.assertEqual(cb_fail.edits, [])
        self.assertTrue(cb_fail.answers[-1][1])  # alert=True
        self.assertIn("NoPerm", cb_fail.answers[-1][0])

        # Once permission is restored, clicking the same fallback button swaps it in place to URL without editing text
        self.b.user.invite_errors.pop(-709)
        self.b.user.invite_links[-709] = "https://t.me/+recovered709"
        cb_ok = await self.click(noperm_msg.kwargs["buttons"], "打开聊天")
        self.assertEqual(len(cb_ok.edits), 1)
        self.assertIsNone(cb_ok.edits[0][0])
        rec_btn = cb_ok.edits[0][1]["buttons"][0][0]
        rec_url = getattr(getattr(rec_btn, "type", None), "url", None) or getattr(rec_btn, "url", None)
        self.assertEqual(rec_url, "https://t.me/+recovered709")

    async def test_sent_contact_card_recovers_region_from_committed_message_by_server_id_and_echo(self):
        import asyncio
        from unittest import mock
        from tests.fakes import _png

        self.b._card_commit_wait = 1.0
        self.b._card_commit_poll = 0.05
        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        # Contact endpoint returns NO region (matching real agent-wechat /contacts/{id});
        # region only lives in the committed type-42 contact_card message summary.
        self.daemon.add_contact(
            "wxid_demo_chen", "陈示例", nickname="星河·示例号", remark="陈示例",
            alias="demo_chen_01", relation="friend",
        )
        self.daemon.add_contact(
            "wxid_ken", "Ken Remark", nickname="Kenji", remark="Ken Remark",
            alias="ken_wx", relation="friend",
        )
        self.b.store.link("9@chatroom", -710, "👥 Team")

        # 1) POST /sends returns only serverId="901" (no localMessageId), while committed message is in thread_messages
        self.daemon.card_avatars["m_card_901"] = (AVATAR, "image/png")
        self.daemon.add_message(
            "m_card_901", "9@chatroom", body="[Shared contact]\n星河·示例号", type_=42,
            direction="outgoing", sender="wxid_me", server="901", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card", "cardKind": "personal",
                "nickname": "星河·示例号", "alias": "demo_chen_01",
                "region": "Shanghai", "contactId": "wxid_demo_chen", "avatarAvailable": True,
            },
        )
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))) as render_mock:
            await self.b.on_tg_message(tg_event(-710, 6001, "/card wxid_demo_chen"))
        self.assertEqual(render_mock.call_args.kwargs["region"], "Shanghai")
        self.assertEqual(render_mock.call_args.kwargs["remark"], "陈示例")
        self.assertEqual(render_mock.call_args.kwargs["avatar_bytes"], AVATAR)
        self.assertIn("m_card_901", self.daemon.card_avatar_requests)
        sent_card = self.b.user.sent[-1]
        self.assertEqual(self.b.store.wx_entry_for_tg(-710, sent_card.id), ("9@chatroom", "m_card_901", "901"))

        # 2) Committed message is NOT yet in thread_messages when /sends settles; arrives asynchronously via
        #    message.committed echo (serverId="902") -> wakes waiter immediately, populates region="Tokyo",
        #    and the echo itself is NOT forwarded as a duplicate bot message.
        bot_count_before = len(self.b.bot.sent)

        async def push_echo_soon():
            await asyncio.sleep(0.03)
            self.daemon.add_message(
                "m_card_902", "9@chatroom", body="[Shared contact]\nKenji", type_=42,
                direction="outgoing", sender="wxid_me", server="902", createdAt="2099-01-01T00:00:00+00:00",
                summary={
                    "kind": "contact_card", "cardKind": "personal",
                    "nickname": "Kenji", "alias": "ken_wx",
                    "region": "Tokyo", "contactId": "wxid_ken",
                },
            )
            await self.b.handle_event({
                "cursor": "60", "kind": "message.committed",
                "data": {"messageId": "m_card_902", "threadId": "9@chatroom", "origin": "local_send", "direction": "outgoing"},
            })

        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))) as render_mock2:
            echo_task = asyncio.create_task(push_echo_soon())
            try:
                await self.b.on_tg_message(tg_event(-710, 6002, "/card wxid_ken"))
            finally:
                await echo_task
        self.assertEqual(render_mock2.call_args.kwargs["region"], "Tokyo")
        self.assertEqual(len(self.b.bot.sent), bot_count_before)
        sent_card2 = self.b.user.sent[-1]
        self.assertEqual(self.b.store.wx_entry_for_tg(-710, sent_card2.id), ("9@chatroom", "m_card_902", "902"))

        # 3) Previously seen contact card caches region ("Paris") as a last-resort fallback if a later
        #    outgoing send commits without summary.region and /contacts/{id} has no region either.
        self.daemon.add_contact("wxid_cached", "Cached Remark", nickname="Pierre", alias="pierre_wx", relation="friend")
        self.daemon.add_message(
            "m_card_in_paris", "9@chatroom", body="[Shared contact]\nPierre", type_=42,
            direction="incoming", sender="wxid_other", server="7771", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card", "cardKind": "personal",
                "nickname": "Pierre", "alias": "pierre_wx",
                "region": "Paris", "contactId": "wxid_cached",
            },
        )
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))):
            await self.b.handle_event({
                "cursor": "61", "kind": "message.committed",
                "data": {"messageId": "m_card_in_paris", "threadId": "9@chatroom", "origin": "live", "direction": "incoming"},
            })
        self.b._card_commit_wait = 0.0
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))) as render_mock3:
            await self.b.on_tg_message(tg_event(-710, 6003, "/card wxid_cached"))
        self.assertEqual(render_mock3.call_args.kwargs["region"], "Paris")

    async def test_card_command_uses_bot_inline_mode_with_buttons_and_falls_back_cleanly(self):
        from unittest import mock
        from telethon import errors, types
        from tests.fakes import _FakeInlineQueryEvent, _png

        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.daemon.add_contact(
            "wxid_bob", "Bob Remark", nickname="Bobby", remark="Bob Remark",
            alias="bob_wx", region="Shanghai", relation="friend",
        )
        self.daemon.add_contact(
            "wxid_unbound", "Unbound", nickname="Unbound Nick", alias="unbound_wx", relation="friend",
        )
        self.b.store.link("9@chatroom", -710, "👥 Team")
        self.b.store.link("wxid_bob", -720, "Bob Remark")
        self.b.user.invite_links[-720] = "https://t.me/+bob720"

        # Wire real inline handler between FakeUser and FakeBot
        self.b.bot.inline_handler = self.b.on_bot_inline_query
        self.b.user.inline_bot = self.b.bot
        self.b.user.inline_sender_id = self.b.owner_id

        # Echo every user send back into on_tg_message (including via_bot_id) to guarantee zero WeChat loops
        async def echo_user_send(sent_obj):
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, sent_obj.message,
                media=sent_obj.media, media_uid=sent_obj._media_uid,
                via_bot_id=sent_obj.via_bot_id,
            ))
        self.b.user.on_send = echo_user_send

        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))):
            # 1) Bound friend -> uploads photo via UploadMediaRequest (testing peer fallback from chat_id to owner_id),
            #    answers inline query with cache_time=0 & private=True, and posts via inline mode with URL button
            self.b.bot.upload_media_errors = [errors.PeerIdInvalidError(request=None)]
            self.b.user.ops.clear()
            sends_before = len(self.daemon.sends)
            await self.b.on_tg_message(tg_event(-710, 7001, "/card wxid_bob"))
            self.assertEqual(len(self.daemon.sends), sends_before + 1)
            self.assertEqual([op for op, _ in self.b.user.ops], ["delete_messages", "send_inline"])
            self.assertEqual(len(self.b.bot.upload_media_peers), 2)
            self.assertIsInstance(self.b.bot.upload_media_peers[0], types.InputPeerChat)
            self.assertIsInstance(self.b.bot.upload_media_peers[1], types.InputPeerUser)
            self.assertEqual(self.b.bot.inline_events[-1].answered[-1]["cache_time"], 0)
            self.assertTrue(self.b.bot.inline_events[-1].answered[-1]["private"])
            inline_msg = self.b.user.inline_sent[-1]
            self.assertIsNotNone(inline_msg.via_bot_id)
            self.assertEqual(inline_msg.file.name, "contact-card.png")
            self.assertEqual(inline_msg.kwargs["caption"], "微信号：bob_wx")
            self.assertNotIn("打开聊天", inline_msg.kwargs["caption"])
            btn0 = inline_msg.reply_markup.rows[0].buttons[0]
            self.assertEqual(btn0.text, "💬 打开聊天")
            self.assertEqual(btn0.type.url, "https://t.me/+bob720")
            self.assertIsNotNone(self.b.store.wx_for_tg(-710, inline_msg.id))

            # 2) Unbound friend -> posts via inline mode with "💬 发起聊天（建群）" callback button
            await self.b.on_tg_message(tg_event(-710, 7002, "/card wxid_unbound"))
            unbound_msg = self.b.user.inline_sent[-1]
            btn_u = unbound_msg.reply_markup.rows[0].buttons[0]
            self.assertIn("发起聊天", btn_u.text)
            self.assertTrue(btn_u.type.data.startswith(b"ui:"))

            # 3) /card me (no action button) -> sends directly via self.user.send_file WITHOUT inline query / via_bot
            queries_before = len(self.b.user.inline_queries)
            await self.b.on_tg_message(tg_event(-710, 7003, "/card me"))
            self.assertEqual(len(self.b.user.inline_queries), queries_before)
            me_msg = self.b.user.sent[-1]
            self.assertIsNone(me_msg.via_bot_id)
            self.assertEqual(me_msg.file.name, "contact-card.png")

            # 4) Text-only mode (`link_card_images = False`) -> sends inline article with URL button
            self.b.cfg.bridge.link_card_images = False
            try:
                await self.b.on_tg_message(tg_event(-710, 7004, "/card wxid_bob"))
                text_inline = self.b.user.inline_sent[-1]
                self.assertIsNone(text_inline.file)
                self.assertIn("个人名片", text_inline.text)
                self.assertIn("Bobby", text_inline.text)
                self.assertEqual(text_inline.reply_markup.rows[0].buttons[0].type.url, "https://t.me/+bob720")
            finally:
                self.b.cfg.bridge.link_card_images = True

            # 5) BotInlineDisabledError -> cleanly falls back to direct self.user.send_file with caption jump link
            self.b.user.inline_error = errors.BotInlineDisabledError(request=None)
            self.b.user.ops.clear()
            try:
                await self.b.on_tg_message(tg_event(-710, 7005, "/card wxid_bob"))
            finally:
                self.b.user.inline_error = None
            self.assertEqual([op for op, _ in self.b.user.ops], ["delete_messages", "send_file"])
            fb_msg = self.b.user.sent[-1]
            self.assertIsNone(fb_msg.via_bot_id)
            self.assertIn("微信号：<code>bob_wx</code>", fb_msg.kwargs["caption"])
            self.assertIn('href="https://t.me/+bob720"', fb_msg.kwargs["caption"])

            # 6) ChatSendInlineForbiddenError on click() -> cleanly falls back to direct send_file (no duplicate)
            self.b.user.inline_click_error = [errors.ChatSendInlineForbiddenError(request=None)]
            self.b.user.ops.clear()
            await self.b.on_tg_message(tg_event(-710, 7006, "/card wxid_bob"))
            self.assertEqual([op for op, _ in self.b.user.ops], ["delete_messages", "send_file"])
            fb2 = self.b.user.sent[-1]
            self.assertIsNone(fb2.via_bot_id)
            self.assertIn('href="https://t.me/+bob720"', fb2.kwargs["caption"])

        # 7) Non-owner inline query is rejected with empty results and does not consume owner's pending token
        self.b._inline_cards["card:secret"] = {
            "photo": None, "caption": "secret", "buttons": None, "title": "secret", "expires": 1e18,
        }
        stranger_ev = _FakeInlineQueryEvent(self.b.bot, sender_id=123456, text="card:secret")
        await self.b.on_bot_inline_query(stranger_ev)
        self.assertEqual(stranger_ev.answered[-1]["results"], [])
        self.assertIn("card:secret", self.b._inline_cards)

    async def test_v42_contact_region_dict_formatting_and_sent_card(self):
        from unittest import mock
        from bridge.contacts import format_contact_region
        from tests.fakes import _png

        self.assertEqual(
            format_contact_region({"region": {"country": "CN", "province": "Guangdong", "city": "Shenzhen"}}),
            "Guangdong Shenzhen",
        )
        self.assertEqual(
            format_contact_region({"region": {"country": "CN", "province": "Beijing", "city": "Beijing"}}),
            "Beijing",
        )
        self.assertEqual(
            format_contact_region({"region": {"country": "CN", "province": None, "city": None}}),
            "CN",
        )
        self.assertEqual(
            format_contact_region({"region": {"country": "US", "province": "California", "city": "San Francisco"}}),
            "US California San Francisco",
        )
        self.assertEqual(
            format_contact_region({"region": {"country": None, "province": None, "city": None}}, fallback="上海"),
            "上海",
        )

        self.b._card_commit_wait = 0.0
        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.daemon.add_contact(
            "wxid_v42_reg", "深圳好友", nickname="Alex", alias="alex_sz", relation="friend",
            region={"country": "CN", "province": "Guangdong", "city": "Shenzhen"},
        )
        self.b.store.link("9@chatroom", -711, "👥 Team")
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))) as render_mock:
            await self.b.on_tg_message(tg_event(-711, 8001, "/card wxid_v42_reg"))
        self.assertEqual(render_mock.call_args.kwargs["region"], "Guangdong Shenzhen")

    async def test_v42_wecom_labels_guard_and_wecom_friend_request_flows(self):
        from unittest import mock
        from tests.fakes import _png

        wecom_id = "25984000001@openim"
        self.daemon.add_contact(
            wecom_id, "陈经理", nickname="陈经理", relation="friend",
            privacyVersion="w1", privacyUnavailable="ordinary_contact_required",
        )
        self.daemon.add_thread(wecom_id, "陈经理")
        self.b.store.link(wecom_id, -712, "陈经理")

        # 1) /contact card for WeCom contact hides "🏷 编辑标签" even when privacyVersion is present
        text, buttons = await self.b.contact_card(wecom_id)
        flat = [lbl for row in self.labels(buttons) for lbl in row]
        self.assertNotIn("🏷 编辑标签", flat)
        self.assertIn("🗑 删除好友", flat)
        self.assertIn("不支持设置朋友圈权限", text)

        # Label picker & /labels in WeCom chat both reject cleanly without calling contact_labels
        p_text, p_btns = await self.b._build_contact_label_picker(wecom_id, from_card=True)
        self.assertIn("企业微信联系人不支持设置标签", p_text)
        self.assertIsNotNone(p_btns)
        await self.b.on_tg_message(tg_event(-712, 8002, "/labels"))
        self.assertIn("企业微信联系人不支持设置标签", self.b.bot.sent[-1].text)

        # 2) Incoming WeCom friend request hides "🔒 通过（仅聊天）" and blocks stale chats_only callbacks
        self.daemon.add_request(
            "req_w1", "25984000002@openim", "王企微", "你好，来自项目群",
            direction="incoming", actionable=True, version="v1",
        )
        r_text, r_btns = self.b._request_card(self.daemon.requests["req_w1"])
        r_flat = [lbl for row in self.labels(r_btns) for lbl in row]
        self.assertIn("✅ 通过", r_flat)
        self.assertIn("💬 通过并聊天", r_flat)
        self.assertNotIn("🔒 通过（仅聊天）", r_flat)
        self.assertIn("🗑 删除记录", r_flat)

        calls_before = len(self.daemon.request_calls)
        stale_cb = _CallbackEvent(999, b"ui:stale")
        await self.b._ui_request_accept(
            stale_cb, {"rid": "req_w1", "name": "王企微", "peer": "25984000002@openim", "mode": "chats_only"},
        )
        self.assertEqual(len(self.daemon.request_calls), calls_before)
        self.assertIn("企业微信联系人不支持该朋友权限设置", stale_cb.edits[-1][0])

        # 3) /add discovering a WeCom contact hides "发送（仅聊天）" and handles wecomOutcome="added"
        self.daemon.discovery = {
            "source": "wecom",
            "recipientRef": "ref_wecom_1",
            "contactId": None,
            "request": None,
        }
        self.daemon.contact_op = {
            "id": "ctop",
            "state": "succeeded",
            "result": {"wecomOutcome": "added", "contactId": "25984000002@openim"},
        }
        disc_reply = await self.cmd("/add 25984000002@openim 你好")
        d_flat = [lbl for row in self.labels(disc_reply[1]["buttons"]) for lbl in row]
        self.assertIn("📨 添加企业微信联系人", d_flat)
        self.assertNotIn("🔒 发送（仅聊天）", d_flat)

        cb_add = await self.click(disc_reply[1]["buttons"], "添加企业微信联系人")
        self.assertIn("已直接添加企业微信联系人", cb_add.edits[-1][0])
        self.assertTrue(any("发起聊天" in lbl or "打开聊天" in lbl for row in self.labels(cb_add.edits[-1][1]["buttons"]) for lbl in row))

        # 4) Received WeCom contact card (type 66) with recipientRef -> wecomOutcome="added" swaps button to open chat
        self.daemon.add_message(
            "m_wecom_card_add", wecom_id, body="[Shared WeCom contact]\n李企微", type_=66,
            direction="incoming", sender=wecom_id, server="8801", createdAt="2099-01-01T00:00:00+00:00",
            summary={
                "kind": "contact_card", "cardKind": "wecom",
                "nickname": "李企微", "username": "25984000003@openim",
                "organization": "星辰科技", "recipientRef": "ref_card_wecom",
            },
        )
        self.daemon.contact_op = {
            "id": "ctop",
            "state": "succeeded",
            "result": {"wecomOutcome": "added", "contactId": "25984000003@openim"},
        }
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))):
            await self.b.handle_event({
                "cursor": "99", "kind": "message.committed",
                "data": {"messageId": "m_wecom_card_add", "threadId": wecom_id, "origin": "live", "direction": "incoming"},
            })
        card_msg = self.b.bot.sent[-1]
        cb_card = await self.click(card_msg.kwargs["buttons"], "添加微信好友")
        self.assertIn("已直接添加", cb_card.answers[-1][0])
        self.assertTrue(any("发起聊天" in lbl or "打开聊天" in lbl for row in self.labels(cb_card.edits[-1][1]["buttons"]) for lbl in row))

    async def test_v42_contact_card_wecom_open_group_discovery_optional_keys_and_music_cards(self):
        from unittest import mock
        from bridge import cards
        from bridge.formatting import APP_TYPE_NAMES, _link_body, _link_url
        from tests.fakes import _png

        # 1) Saved WeCom contact card (type 66 with contactId) renders open-chat button
        wecom_saved = "25984000010@openim"
        self.daemon.add_contact(
            wecom_saved, "赵企微", nickname="赵企微", relation="friend",
            privacyVersion="w5", privacyUnavailable="ordinary_contact_required",
            source={"code": 17, "kind": "contact_card"},
            addedAt="2026-08-10T02:00:00Z",
            classification={
                "category": "openim",
                "openIm": {
                    "wordings": [{"languageId": 1, "text": "云海互联"}],
                    "channelsUsername": "v2_zhao_ch",
                    "customInfo": [{"title": "部门", "text": "研发部", "iconUrl": None, "imageUrls": []}],
                },
            },
        )
        card_txt, _ = await self.b.contact_card(wecom_saved)
        self.assertIn("通过名片分享添加", card_txt)
        self.assertIn("2026-08-10", card_txt)
        self.assertIn("企业：云海互联", card_txt)
        self.assertIn("部门：研发部", card_txt)
        self.assertIn("v2_zhao_ch", card_txt)

        btns = await self.b._contact_card_buttons({
            "id": "m_wc_saved", "threadId": "wxid_other",
            "summary": {"kind": "contact_card", "cardKind": "wecom", "nickname": "赵企微", "contactId": wecom_saved},
        })
        self.assertIsNotNone(btns)
        self.assertTrue(any("发起聊天" in lbl or "打开聊天" in lbl for row in self.labels(btns) for lbl in row))

        # 2) _discover_contact_with_context retries with remembered @chatroom on wecom_context_required
        target_wc = "25984000011@openim"
        self.b.names[("888@chatroom", target_wc)] = "群企微"
        orig_discover = self.b.wx.discover_contact
        seen_calls: list[tuple[str, str | None]] = []

        async def mock_discover(q: str, *, group_id: str | None = None):
            seen_calls.append((q, group_id))
            if not group_id:
                from bridge.wechat import WeChatError
                raise WeChatError(400, "wecom_context_required")
            return {"displayName": q, "source": "wecom", "recipientRef": "ref_ctx", "contactId": None, "request": None}

        with mock.patch.object(self.b.wx, "discover_contact", side_effect=mock_discover):
            res = await self.b._discover_contact_with_context(target_wc)
        self.assertEqual(seen_calls, [(target_wc, None), (target_wc, "888@chatroom")])
        self.assertEqual(res["recipientRef"], "ref_ctx")

        # 3) Repeatable contact mutations work without Idempotency-Key (v4.2.0 #1121)
        self.daemon.add_contact("wxid_optkey", "OptKey", relation="friend", privacyVersion="v1")
        self.daemon.request_calls.clear()
        op_rmk = await self.b.wx.set_contact_remark("wxid_optkey", "新名", "v1")
        self.assertEqual(op_rmk["state"], "succeeded")
        self.assertIsNone(self.daemon.request_calls[-1][3])
        op_del = await self.b.wx.remove_contact("wxid_optkey")
        self.assertEqual(op_del["state"], "succeeded")
        self.assertIsNone(self.daemon.request_calls[-1][3])

        # 4) Music cards (49/3 & 49/76) with v4.2.0 link.music
        self.assertEqual(APP_TYPE_NAMES[76], "音乐视频")
        mv_link = {
            "title": "夜曲",
            "description": None,
            "url": None,
            "sourceName": None,
            "music": {
                "subtype": 76,
                "singer": "周杰伦",
                "album": "十一月的萧邦",
                "appName": "QQ音乐",
                "dataUrl": "https://music.example/yequ.mp3",
                "lowUrl": "https://y.qq.com/song/yequ",
            },
        }
        src = cards.identify_link_source(mv_link, 76)
        self.assertEqual(src.brand, "music")
        self.assertEqual(src.label, "QQ音乐")
        self.assertEqual(src.button_label, "🎵 打开音乐视频")
        self.assertEqual(_link_url(mv_link), "https://y.qq.com/song/yequ")
        body = _link_body(mv_link, 76, inline_url=True)
        self.assertIn("周杰伦 · 十一月的萧邦", body)
        self.assertIn("来自 QQ音乐", body)

        self.daemon.add_thread("9@chatroom", "Team", kind="group")
        self.b.store.link("9@chatroom", -715, "👥 Team")
        self.daemon.add_message(
            "m_mv_76", "9@chatroom", body="[Music]\n夜曲", type_=49, app_type=76,
            direction="incoming", sender="wxid_other", server="9176",
            createdAt="2099-01-01T00:00:00+00:00", link=mv_link,
        )
        with mock.patch("bridge.cards.render_link_card", return_value=_png(800, 220, (255, 255, 255))) as r_mock:
            await self.b.handle_event({
                "cursor": "105", "kind": "message.committed",
                "data": {"messageId": "m_mv_76", "threadId": "9@chatroom", "origin": "live", "direction": "incoming"},
            })
        self.assertEqual(r_mock.call_args.kwargs["app_type"], 76)
        self.assertEqual(r_mock.call_args.kwargs["description"], "周杰伦 · 十一月的萧邦")
        self.assertEqual(r_mock.call_args.kwargs["source_name"], "QQ音乐")
        self.assertEqual(self.b.bot.sent[-1].kwargs["buttons"][0][0].text, "🎵 打开音乐视频")

    async def test_v43_contact_star_block_client_card_and_filters(self):
        # 1) Client methods: set_contact_starred, set_contact_blocked (no Idempotency-Key), and ?blocked= filter
        self.daemon.add_contact(
            "wxid_star", "星标同学", nickname="Star", relation="friend",
            privacyVersion="v1", starred=False, blocked=False,
        )
        self.daemon.add_contact(
            "wxid_blk", "拉黑同学", nickname="Blocked", relation="friend",
            privacyVersion="v1", starred=False, blocked=True,
        )
        self.daemon.request_calls.clear()
        op_s = await self.b.wx.set_contact_starred("wxid_star", True, "v1")
        self.assertEqual(op_s["state"], "succeeded")
        self.assertEqual(self.daemon.request_calls[-1][:3], ("PATCH", "contacts/wxid_star", {"expectedVersion": "v1", "starred": True}))
        self.assertIsNone(self.daemon.request_calls[-1][3])
        self.assertTrue(self.daemon.contacts["wxid_star"]["starred"])

        op_b = await self.b.wx.set_contact_blocked("wxid_star", True, "v1x")
        self.assertEqual(op_b["state"], "succeeded")
        self.assertEqual(self.daemon.request_calls[-1][:3], ("PATCH", "contacts/wxid_star", {"expectedVersion": "v1x", "blocked": True}))
        self.assertIsNone(self.daemon.request_calls[-1][3])
        self.assertTrue(self.daemon.contacts["wxid_star"]["blocked"])

        only_blocked = await self.b.wx.list_contacts(relation="friend", blocked=True)
        self.assertEqual({c["id"] for c in only_blocked}, {"wxid_star", "wxid_blk"})
        not_blocked = await self.b.wx.search_contacts("同学", relation="friend", blocked=False)
        self.assertEqual(not_blocked, [])

        # Unblock wxid_star for card UI tests
        await self.b.wx.set_contact_blocked("wxid_star", False, self.daemon.contacts["wxid_star"]["privacyVersion"])

        # 2) Plain /contact card shows star/block badges and inline actions; older daemon hides them
        self.b.store.link("wxid_star", -730, "星标同学")
        card_text, card_btns = await self.b.contact_card("wxid_star")
        self.assertIn("⭐ 星标朋友", card_text)
        flat = [lbl for row in self.labels(card_btns) for lbl in row]
        self.assertIn("☆ 取消星标", flat)
        self.assertIn("🚫 加入黑名单", flat)

        # Unstar via inline button
        cb1 = await self.click(card_btns, "取消星标", chat_id=-730)
        self.assertFalse(self.daemon.contacts["wxid_star"]["starred"])
        self.assertIn("已取消星标朋友", cb1.edits[-1][0])

        # Block asks for confirmation first, then blocks on confirm, then unblocks directly
        cb2 = await self.click(cb1.edits[-1][1]["buttons"], "加入黑名单", chat_id=-730)
        self.assertIn("确定要将", cb2.edits[-1][0])
        self.assertFalse(self.daemon.contacts["wxid_star"]["blocked"])
        cb3 = await self.click(cb2.edits[-1][1]["buttons"], "确认加入黑名单", chat_id=-730)
        self.assertTrue(self.daemon.contacts["wxid_star"]["blocked"])
        self.assertIn("🚫 已加入黑名单", cb3.edits[-1][0])
        cb4 = await self.click(cb3.edits[-1][1]["buttons"], "移出黑名单", chat_id=-730)
        self.assertFalse(self.daemon.contacts["wxid_star"]["blocked"])
        self.assertIn("🔓 已移出黑名单", cb4.edits[-1][0])

        # 3) Group invite/newgroup friend candidates exclude blocked friends
        items, _ = await self.b._friend_candidates("同学", set())
        ids = {i["id"] for i in items}
        self.assertIn("wxid_star", ids)
        self.assertNotIn("wxid_blk", ids)


if __name__ == "__main__":
    unittest.main()
