"""Tests for bot command menus, /members, interactive /link, /find, and /open pickers."""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from telethon import errors, types

from tests.fakes import BridgeTestMixin, _CallbackEvent, tg_event


class CommandAndPickerTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_group_mentions_and_members_command(self):
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.daemon.group_members["123@chatroom"] = [
            {"id": "demo_u01", "displayName": "示例-LinMei", "mentionName": "示例-LinMei", "roomDisplayName": None},
            {"id": "wxid_demo_sam", "displayName": "SamLee", "mentionName": "SamLee", "roomDisplayName": None},
            {"id": "wxid_demo_hub", "displayName": "AC Office", "mentionName": "AC EU&UK Sample Hub Office",
             "roomDisplayName": "AC EU&UK Sample Hub Office"},
        ]
        self.daemon.add_message("g1", "123@chatroom", "hi", sender="wxid_demo_sam")
        await self.event("g1", "123@chatroom")
        chat = self.b.store.chat_for_thread("123@chatroom")

        await self.b.on_tg_message(tg_event(chat, 10, "/members"))
        self.assertIn("<code>@示例-LinMei</code>", self.b.bot.sent[-1].text)
        self.assertIn("<code>@AC EU&amp;UK Sample Hub Office</code>", self.b.bot.sent[-1].text)
        self.assertEqual(self.daemon.sends, [])

        await self.b.on_tg_message(tg_event(chat, 11, "/members@mybot samlee"))
        self.assertIn("<code>@SamLee</code>", self.b.bot.sent[-1].text)
        self.assertNotIn("示例-LinMei", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(
            chat, 12, "@samlee你好 @AC EU&UK Sample Hub Office 看下 @示例-LinMei 邮箱 test@SamLee.com"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body["kind"], "text")
        self.assertEqual(
            body["text"],
            "@samlee\u2005你好 @AC EU&UK Sample Hub Office\u2005看下 @示例-LinMei\u2005邮箱 test@SamLee.com",
        )
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_demo_sam", "wxid_demo_hub", "demo_u01"],
            "positions": [
                {"start": 0, "end": 8, "index": 0},
                {"start": 11, "end": 39, "index": 1},
                {"start": 42, "end": 53, "index": 2},
            ],
        })

        await self.b.on_tg_message(tg_event(chat, 13, "@所有人 开会了"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body["text"], "@所有人\u2005开会了")
        self.assertEqual(body["mentions"], {
            "all": True,
            "userIds": [],
            "positions": [{"start": 0, "end": 5, "index": 0}],
        })

        await self.b.on_tg_message(tg_event(chat, 14, "mail me at foo@all.com"))
        body, _ = self.daemon.sends[-1]
        self.assertNotIn("mentions", body)

        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("m1", "wxid_bob", "hi")
        await self.event("m1", "wxid_bob")
        dm_chat = self.b.store.chat_for_thread("wxid_bob")
        await self.b.on_tg_message(tg_event(dm_chat, 20, "/members"))
        self.assertIn("只有在微信群聊里", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(dm_chat, 21, "@SamLee hi"))
        self.assertNotIn("mentions", self.daemon.sends[-1][0])

    async def test_group_member_search_nickname_and_alias(self):
        self.daemon.add_thread("room@chatroom", "Book Club", kind="group")
        self.daemon.group_members["room@chatroom"] = [
            {
                "id": "wxid_a1",
                "username": "wxid_a1",
                "displayName": "Book club",
                "roomDisplayName": "Lantern",
                "nickname": "Serena",
                "alias": "sreads42",
                "mentionName": "Lantern",
            },
            {
                "id": "wxid_b2",
                "username": "wxid_b2",
                "displayName": "Quiet",
                "roomDisplayName": None,
                "nickname": "Other",
                "alias": None,
                "mentionName": "Quiet",
            },
        ]
        self.daemon.add_message("rm1", "room@chatroom", "hi", sender="wxid_b2")
        await self.event("rm1", "room@chatroom")
        chat = self.b.store.chat_for_thread("room@chatroom")

        # 1) Unfiltered /members shows remark + nickname concisely (without noise from alias)
        await self.b.on_tg_message(tg_event(chat, 10, "/members"))
        self.assertIn("<code>@Lantern</code> （Book club · Serena）", self.b.bot.sent[-1].text)
        self.assertNotIn("sreads42", self.b.bot.sent[-1].text)
        self.assertIsNone(self.daemon.member_searches[-1][1])

        # 2) Searching by nickname / alias / multi-term AND sends `?search=` and displays matched alias
        await self.b.on_tg_message(tg_event(chat, 11, "/members serena"))
        self.assertEqual(self.daemon.member_searches[-1], ("room@chatroom", "serena"))
        self.assertIn("<code>@Lantern</code> （Book club · Serena）", self.b.bot.sent[-1].text)
        self.assertNotIn("Quiet", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(chat, 12, "/members sreads42"))
        self.assertEqual(self.daemon.member_searches[-1], ("room@chatroom", "sreads42"))
        self.assertIn("<code>@Lantern</code> （Book club · Serena · 微信号 sreads42）", self.b.bot.sent[-1].text)
        self.assertNotIn("Quiet", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(chat, 13, "/members serena lantern"))
        self.assertIn("<code>@Lantern</code>", self.b.bot.sent[-1].text)
        self.assertNotIn("Quiet", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(chat, 14, "/members serena quiet"))
        self.assertIn("没有匹配的群成员", self.b.bot.sent[-1].text)

        # 3) @nickname and @alias resolve to the member even behind a remark and roomDisplayName
        await self.b.on_tg_message(tg_event(chat, 16, "@Serena 看下这个"))
        self.assertEqual(self.daemon.sends[-1][0]["text"], "@Serena\u2005看下这个")
        self.assertEqual(self.daemon.sends[-1][0]["mentions"], {
            "all": False,
            "userIds": ["wxid_a1"],
            "positions": [{"start": 0, "end": 8, "index": 0}],
        })
        await self.b.on_tg_message(tg_event(chat, 17, "ping @sreads42"))
        self.assertEqual(self.daemon.sends[-1][0]["text"], "ping @sreads42\u2005")
        self.assertEqual(self.daemon.sends[-1][0]["mentions"], {
            "all": False,
            "userIds": ["wxid_a1"],
            "positions": [{"start": 5, "end": 15, "index": 0}],
        })

    async def test_group_mentions_inline_positions_prevent_duplicate(self):
        """Mirror agent-wechat's mention_send::render contract so inline mentions never duplicate."""

        def render_like_agent_wechat(body: dict, names: dict[str, str]) -> str:
            text = body["text"]
            m = body["mentions"]
            user_ids = m.get("userIds") or []
            mention_all = bool(m.get("all"))
            positions = m.get("positions") or []
            self.assertEqual(mention_all, len(user_ids) == 0, f"all vs userIds invalid: {m}")
            recipients = 1 if mention_all else len(user_ids)
            if not positions:
                prefix = "".join(
                    f"@{'all' if mention_all else names[user_ids[i]]}\u2005"
                    for i in range(recipients)
                )
                return prefix + text
            utf16_bytes = text.encode("utf-16-le")
            total_units = len(utf16_bytes) // 2
            covered: set[int] = set()
            prev_end = 0
            out: list[str] = []
            for pos in positions:
                start, end, idx = pos["start"], pos["end"], pos["index"]
                self.assertGreaterEqual(start, prev_end)
                self.assertLess(start, end)
                self.assertLessEqual(end, total_units)
                self.assertGreaterEqual(idx, 0)
                self.assertLess(idx, recipients)
                span = utf16_bytes[start * 2:end * 2].decode("utf-16-le")
                self.assertTrue(span.startswith("@") and span.endswith("\u2005"), f"bad span: {span!r}")
                label = span[1:-1]
                self.assertTrue(label.strip() and "\u2005" not in label)
                out.append(utf16_bytes[prev_end * 2:start * 2].decode("utf-16-le"))
                out.append(f"@{'all' if mention_all else names[user_ids[idx]]}\u2005")
                prev_end = end
                covered.add(idx)
            self.assertEqual(len(covered), recipients, f"uncovered recipients: {m}")
            out.append(utf16_bytes[prev_end * 2:].decode("utf-16-le"))
            return "".join(out)

        self.daemon.add_thread("room_dup@chatroom", "Project", kind="group")
        self.daemon.group_members["room_dup@chatroom"] = [
            {"id": "wxid_demo_dot", "displayName": "DemoOne.Z", "mentionName": "DemoOne.Z"},
            {"id": "wxid_bob", "displayName": "Bob🐶", "mentionName": "Bob🐶"},
            {"id": "wxid_dup1", "displayName": "Alice", "mentionName": "Alice"},
            {"id": "wxid_dup2", "displayName": "Alice", "mentionName": "Alice"},
        ]
        names = {
            "wxid_demo_dot": "DemoOne.Z",
            "wxid_bob": "Bob🐶",
            "wxid_dup1": "Alice",
            "wxid_dup2": "Alice",
        }
        self.daemon.add_message("d0", "room_dup@chatroom", "hi", sender="wxid_demo_dot")
        await self.event("d0", "room_dup@chatroom")
        chat = self.b.store.chat_for_thread("room_dup@chatroom")

        # 1) Exact bug report: mention-only "@DemoOne.Z" must appear once in WeChat, not twice
        await self.b.on_tg_message(tg_event(chat, 100, "@DemoOne.Z"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["text"], "@DemoOne.Z\u2005")
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_demo_dot"],
            "positions": [{"start": 0, "end": 11, "index": 0}],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "@DemoOne.Z\u2005")

        # 2) Inline mention in middle of sentence + space normalization
        await self.b.on_tg_message(tg_event(chat, 101, "请 @DemoOne.Z 看一下"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["text"], "请 @DemoOne.Z\u2005看一下")
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_demo_dot"],
            "positions": [{"start": 2, "end": 13, "index": 0}],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "请 @DemoOne.Z\u2005看一下")

        # 3) Non-BMP emoji before and inside mention (emoji_to_wechat off and on)
        await self.b.on_tg_message(tg_event(chat, 102, "😀 @Bob🐶 来看下😁"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["text"], "😀 @Bob🐶\u2005来看下😁")
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_bob"],
            "positions": [{"start": 3, "end": 10, "index": 0}],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "😀 @Bob🐶\u2005来看下😁")

        self.b.cfg.bridge.emoji_to_wechat = True
        try:
            await self.b.on_tg_message(tg_event(chat, 103, "😁 @Bob🐶 来看下😁"))
            body = self.daemon.sends[-1][0]
            self.assertEqual(body["text"], "[呲牙] @Bob🐶\u2005来看下[呲牙]")
            self.assertEqual(body["mentions"], {
                "all": False,
                "userIds": ["wxid_bob"],
                "positions": [{"start": 5, "end": 12, "index": 0}],
            })
            self.assertEqual(render_like_agent_wechat(body, names), "[呲牙] @Bob🐶\u2005来看下[呲牙]")
        finally:
            self.b.cfg.bridge.emoji_to_wechat = False

        # 4) Mentioning the same person twice emits 1 userId and 2 positions
        await self.b.on_tg_message(tg_event(chat, 104, "@DemoOne.Z 问下 @DemoOne.Z"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_demo_dot"],
            "positions": [
                {"start": 0, "end": 11, "index": 0},
                {"start": 14, "end": 25, "index": 0},
            ],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "@DemoOne.Z\u2005问下 @DemoOne.Z\u2005")

        # 5) @所有人 alone and combined with @member keeps all/userIds mutually exclusive
        await self.b.on_tg_message(tg_event(chat, 105, "@所有人 @DemoOne.Z 开会"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["text"], "@所有人\u2005@DemoOne.Z 开会")
        self.assertEqual(body["mentions"], {
            "all": True,
            "userIds": [],
            "positions": [{"start": 0, "end": 5, "index": 0}],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "@all\u2005@DemoOne.Z 开会")

        # 6) Newline and punctuation after mention are preserved (only single ' ' or '\u2005' consumed)
        await self.b.on_tg_message(tg_event(chat, 106, "@DemoOne.Z\n你好"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["text"], "@DemoOne.Z\u2005\n你好")
        self.assertEqual(render_like_agent_wechat(body, names), "@DemoOne.Z\u2005\n你好")

        # 7) Two members sharing the same name both get covered positions
        await self.b.on_tg_message(tg_event(chat, 107, "@Alice 看下"))
        body = self.daemon.sends[-1][0]
        self.assertEqual(body["mentions"], {
            "all": False,
            "userIds": ["wxid_dup1", "wxid_dup2"],
            "positions": [
                {"start": 0, "end": 7, "index": 0},
                {"start": 7, "end": 14, "index": 1},
            ],
        })
        self.assertEqual(render_like_agent_wechat(body, names), "@Alice\u2005@Alice\u2005看下")

    async def test_bot_commands_menu_and_management_commands(self):
        await self.b.sync_bot_commands()
        scopes = {s: cmds for s, cmds in self.b.bot.commands}
        self.assertIn(types.BotCommandScopeDefault, scopes)
        self.assertIn(types.BotCommandScopeUsers, scopes)
        self.assertIn(types.BotCommandScopeChats, scopes)
        self.assertIn("chats", [c for c, _ in scopes[types.BotCommandScopeUsers]])
        self.assertIn("rename", [c for c, _ in scopes[types.BotCommandScopeChats]])
        self.assertIn("link", [c for c, _ in scopes[types.BotCommandScopeChats]])

        replies = []

        async def private_cmd(text):
            ev = SimpleNamespace(raw_text=text)
            async def reply(msg, **kw):
                replies.append(msg)
            ev.reply = reply
            await self.b.on_bot_command(ev)

        await private_cmd("/chats")
        self.assertIn("还没有任何已连接的会话", replies[-1])

        self.daemon.add_thread("wxid_alice", "Alice Remark")
        self.daemon.add_message("m1", "wxid_alice", "hi")
        await self.event("m1", "wxid_alice")
        chat = self.b.store.chat_for_thread("wxid_alice")

        await private_cmd("/chats alice")
        self.assertIn("Alice Remark", replies[-1])
        self.assertIn("wxid_alice", replies[-1])

        await self.b.on_tg_message(tg_event(chat, 10, "/wx"))
        self.assertIn("Alice Remark", self.b.bot.sent[-1].text)
        self.assertIn("wxid_alice", self.b.bot.sent[-1].text)

        self.daemon.threads["wxid_alice"]["displayName"] = "Alice New"
        await self.b.on_tg_message(tg_event(chat, 11, "/rename"))
        self.assertEqual(self.b.user.titles[-1][1], "Alice New")
        self.assertIn("已更新群标题：Alice New", self.b.bot.sent[-1].text)
        self.assertEqual(self.b.store.list_threads()[0][2], "Alice New")

        await self.b.on_tg_message(tg_event(chat, 12, "/help"))
        self.assertIn("/rename", self.b.bot.sent[-1].text)
        self.assertIn("/unlink", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(chat, 13, "/unlink"))
        self.assertIsNone(self.b.store.thread_for_chat(chat))
        self.assertIn("已解除当前群与微信会话", self.b.bot.sent[-1].text)

        await private_cmd(f"/link wxid_alice {chat}")
        self.assertEqual(self.b.store.thread_for_chat(chat), "wxid_alice")
        self.assertIn("已绑定", replies[-1])

    async def test_interactive_link_private_and_group(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("123@chatroom", "Product Team", kind="group")
        self.daemon.add_contact("wxid_charlie", "Charlie Zhang")

        # Existing linked group + two unlinked Telegram groups
        self.b.store.link("wxid_alice", -501, "Alice")
        self.b.user.dialogs = [
            SimpleNamespace(id=-501, title="Alice", is_group=True),
            SimpleNamespace(id=-777, title="My Work Group", is_group=True),
            SimpleNamespace(id=-888, title="Family Chat", is_group=True),
            SimpleNamespace(id=12345, title="Private DM", is_group=False),
        ]

        def btn_data(btn):
            return btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data

        def make_private_ev(text):
            sent_box = []
            async def reply(msg, **kw):
                sent_box.append((msg, kw))
                return SimpleNamespace(text=msg, kwargs=kw)
            return SimpleNamespace(sender_id=999, raw_text=text, reply=reply), sent_box

        # 1) Private /link (no args): lists TG groups with unlinked first
        ev, box = make_private_ev("/link")
        await self.b.on_bot_private(ev)
        text, kw = box[-1]
        self.assertIn("点选下方 Telegram 群", text)
        buttons = kw["buttons"]
        self.assertEqual(buttons[0][0].text, "💬 My Work Group")
        self.assertIn("（已绑）", buttons[2][0].text)

        # Unauthorized callback click is rejected
        unauth = _CallbackEvent(111, btn_data(buttons[0][0]))
        await self.b.on_bot_callback(unauth)
        self.assertEqual(unauth.answers, [("只有桥接账号本人可以操作", True)])

        # Pick "My Work Group" -> enters WeChat search/recent picker
        cb_tg = _CallbackEvent(999, btn_data(buttons[0][0]))
        await self.b.on_bot_callback(cb_tg)
        self.assertIn("My Work Group", cb_tg.edits[-1][0])
        self.assertIsNotNone(self.b._link_wait)

        # User types a WeChat name in private chat instead of picking from recent
        ev_kw, box_kw = make_private_ev("Charlie")
        await self.b.on_bot_private(ev_kw)
        kw_text, kw_opts = box_kw[-1]
        self.assertIn("Charlie", kw_text)
        charlie_btn = kw_opts["buttons"][0][0]
        self.assertIn("Charlie Zhang", charlie_btn.text)

        # Click Charlie -> binds wxid_charlie <-> -777 and notifies the group
        cb_bind = _CallbackEvent(999, btn_data(charlie_btn))
        await self.b.on_bot_callback(cb_bind)
        self.assertEqual(self.b.store.thread_for_chat(-777), "wxid_charlie")
        self.assertIsNone(self.b._link_wait)
        self.assertIn("Charlie Zhang", cb_bind.edits[-1][0])
        self.assertEqual(self.b.bot.sent[-1].chat, -777)

        # 2) Private /link <keyword>: search WeChat first, then pick TG group
        ev2, box2 = make_private_ev("/link Product")
        await self.b.on_bot_private(ev2)
        wx_btn = box2[-1][1]["buttons"][0][0]
        self.assertIn("Product Team", wx_btn.text)
        cb_wx = _CallbackEvent(999, btn_data(wx_btn))
        await self.b.on_bot_callback(cb_wx)
        tg_btns = cb_wx.edits[-1][1]["buttons"]
        family_btn = next(r[0] for r in tg_btns if "Family Chat" in r[0].text)
        cb_bind2 = _CallbackEvent(999, btn_data(family_btn))
        await self.b.on_bot_callback(cb_bind2)
        self.assertEqual(self.b.store.thread_for_chat(-888), "123@chatroom")

        # 3) Sending /link directly inside an UNLINKED group where bot is not yet a member
        self.b.bot.dead_chats.add(-999)
        self.b.user.on_invite = lambda cid: self.b.bot.dead_chats.discard(cid)
        unlinked_other_cmd = tg_event(-999, 1, "/help")
        unlinked_other_cmd.is_private = False
        await self.b.on_tg_unlinked_command(unlinked_other_cmd)
        self.assertEqual(self.b.user.invited, [])  # unrelated /commands in unlinked groups are ignored

        unlinked_link = tg_event(-999, 2, "/link Alice")
        unlinked_link.is_private = False
        unlinked_link.chat = SimpleNamespace(title="New Manual Group")
        await self.b.on_tg_unlinked_command(unlinked_link)
        self.assertEqual(self.b.user.invited, [-999])
        group_picker = self.b.bot.sent[-1]
        self.assertEqual(group_picker.chat, -999)
        alice_btn = group_picker.kwargs["buttons"][0][0]
        cb_group_bind = _CallbackEvent(999, btn_data(alice_btn))
        await self.b.on_bot_callback(cb_group_bind)
        self.assertEqual(self.b.store.thread_for_chat(-999), "wxid_alice")
        self.assertIn("已将当前群绑定到微信会话", cb_group_bind.edits[-1][0])

        # 4) Sending /link inside an already-linked group switches its binding
        await self.b.on_tg_message(tg_event(-999, 3, "/link Charlie"))
        charlie_group_btn = self.b.bot.sent[-1].kwargs["buttons"][0][0]
        cb_rebind = _CallbackEvent(999, btn_data(charlie_group_btn))
        await self.b.on_bot_callback(cb_rebind)
        self.assertEqual(self.b.store.thread_for_chat(-999), "wxid_charlie")

    async def test_find_and_open_without_raw_ids(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.daemon.add_thread("wxid_alice", "Alice Wang")
        self.daemon.add_thread("wxid_alan", "Alan Wu")
        self.daemon.add_contact("wxid_david", "David Li")

        def btn_data(btn):
            return btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data

        boxes = []
        async def cmd(text):
            ev = SimpleNamespace(sender_id=999, raw_text=text)
            async def reply(msg, **kw):
                boxes.append((msg, kw))
                return SimpleNamespace(text=msg, kwargs=kw)
            ev.reply = reply
            await self.b.on_bot_private(ev)

        # /find with no args shows recent threads with one-click buttons
        await cmd("/find")
        text, kw = boxes[-1]
        self.assertIn("最近的微信会话", text)
        self.assertIn("Alice Wang", text)
        alice_btn = kw["buttons"][0][0]
        cb_open = _CallbackEvent(999, btn_data(alice_btn))
        await self.b.on_bot_callback(cb_open)
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_alice"))
        self.assertIn("已建立 Telegram 群", cb_open.edits[-1][0])

        # /open with unambiguous keyword opens directly without needing wxid
        await cmd("/open David")
        self.assertIn("已建群：<b>David Li</b>", boxes[-1][0])
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_david"))

        # /open with no args or ambiguous keyword shows buttons
        await cmd("/open")
        self.assertIn("请点选要发起聊天的微信会话", boxes[-1][0])
        await cmd("/open A")
        self.assertIn("找到多个匹配", boxes[-1][0])
        self.assertGreaterEqual(len(boxes[-1][1]["buttons"]), 3)  # Alice + Alan + Cancel

    async def test_find_and_open_jump_urls_for_linked_and_newly_created_chats(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.daemon.add_thread("wxid_alice", "Alice Wang")
        self.daemon.add_thread("wxid_alan", "Alan Wu")
        self.b.store.link("wxid_alice", -510, "Alice Wang")
        self.b.user.invite_links[-510] = "https://t.me/+alice510"

        def btn_url(btn):
            return getattr(getattr(btn, "type", None), "url", None) or getattr(btn, "url", None)

        def btn_data(btn):
            return btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data

        boxes = []

        async def cmd(text):
            ev = SimpleNamespace(sender_id=999, raw_text=text)

            async def reply(msg, **kw):
                boxes.append((msg, kw))
                return SimpleNamespace(text=msg, kwargs=kw)

            ev.reply = reply
            await self.b.on_bot_private(ev)

        # 1) /find uses direct URL button for already-linked Alice and callback button for unlinked Alan
        await cmd("/find")
        find_btns = [row[0] for row in boxes[-1][1]["buttons"]]
        alice_btn = next(b for b in find_btns if "Alice Wang" in b.text)
        alan_btn = next(b for b in find_btns if "Alan Wu" in b.text)
        self.assertEqual(btn_url(alice_btn), "https://t.me/+alice510")
        self.assertIsNone(btn_url(alan_btn))

        # 2) Clicking Alan in /find creates the group and attaches a direct-jump "打开聊天" URL button
        cb = _CallbackEvent(999, btn_data(alan_btn))
        await self.b.on_bot_callback(cb)
        self.assertIn("已建立 Telegram 群", cb.edits[-1][0])
        self.assertEqual(btn_url(cb.edits[-1][1]["buttons"][0][0]), "https://t.me/+inv_501_1")

        # 3) /open <exact> reply includes a direct-jump "打开聊天" URL button (both existing and new)
        await cmd("/open Alice")
        self.assertIn("已经有群了", boxes[-1][0])
        self.assertEqual(btn_url(boxes[-1][1]["buttons"][0][0]), "https://t.me/+alice510")

        # 4) /open picker turns already-linked items into direct URL buttons
        await cmd("/open A")
        pick_btns = [row[0] for row in boxes[-1][1]["buttons"] if "取消" not in row[0].text]
        urls = [btn_url(b) for b in pick_btns]
        self.assertIn("https://t.me/+alice510", urls)
        self.assertIn("https://t.me/+inv_501_1", urls)

    @staticmethod
    def _btn_data(btn):
        return btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data

    async def test_pat_direct_chat_self_and_reply(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b._self_wxid = "wxid_demo_self"
        self.daemon.self_wxid = "wxid_demo_self"
        self.daemon.add_thread("wxid_demo_alice", "Alice")
        self.daemon.add_contact("wxid_demo_alice", "Alice")
        self.daemon.add_message("m_alice_1", "wxid_demo_alice", "在吗", sender="wxid_demo_alice", server="501")
        await self.event("m_alice_1", "wxid_demo_alice")
        chat = self.b.store.chat_for_thread("wxid_demo_alice")
        alice_tg_id = self.b.bot.sent[-1].id
        self.b.store.map_message(chat, "user", alice_tg_id, "wxid_demo_alice", "m_alice_1", "501")

        # 1) Default /pat in direct chat pats peer, deletes cmd, posts silent italic, suppresses echo, supports /recall
        await self.b.on_tg_message(tg_event(chat, 30, "/pat"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {"kind": "pat", "threadId": "wxid_demo_alice", "userId": "wxid_demo_alice"})
        self.assertIn(30, self.b.user.deleted)
        pat_sent = self.b.bot.sent[-1]
        self.assertIn("<i>我 拍了拍 Alice</i>", pat_sent.text)
        self.assertTrue(pat_sent.kwargs.get("silent"))

        # Echo from daemon for our own pat should be suppressed
        before_count = len(self.b.bot.sent)
        await self.event("local-pat-1", "wxid_demo_alice")
        self.assertEqual(len(self.b.bot.sent), before_count)

        # Subsequent /recall on the posted pat message recalls it via daemon
        self.b.store.map_message(chat, "user", pat_sent.id, "wxid_demo_alice", "local-pat-1", "901")
        await self.b.on_tg_message(tg_event(chat, 31, "/recall", reply_to=pat_sent.id))
        self.assertEqual(len(self.daemon.recalls), 1)
        self.assertEqual(self.daemon.recalls[-1][0], "local-pat-1")

        # 2) Reply to peer's message + /pat passes referenceMessageId
        await self.b.on_tg_message(tg_event(chat, 32, "/pat", reply_to=alice_tg_id))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "pat",
            "threadId": "wxid_demo_alice",
            "userId": "wxid_demo_alice",
            "referenceMessageId": "m_alice_1",
        })

        # 3) /pat me pats self
        await self.b.on_tg_message(tg_event(chat, 33, "/pat me"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {"kind": "pat", "threadId": "wxid_demo_alice", "userId": "wxid_demo_self"})
        self.assertIn("拍了拍 自己", self.b.bot.sent[-1].text)

        # 4) Official accounts and filehelper reject /pat
        for blocked_tid in ("gh_demo_news", "filehelper"):
            self.b.store.link(blocked_tid, -7770 if blocked_tid == "gh_demo_news" else -7771, blocked_tid)
            sends_before = len(self.daemon.sends)
            await self.b.on_tg_message(tg_event(self.b.store.chat_for_thread(blocked_tid), 40, "/pat"))
            self.assertEqual(len(self.daemon.sends), sends_before)
            self.assertIn("不支持拍一拍", self.b.bot.sent[-1].text)

    async def test_pat_group_reply_search_picker_and_errors(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b._self_wxid = "wxid_demo_self"
        self.daemon.self_wxid = "wxid_demo_self"
        room = "demo_room@chatroom"
        self.daemon.add_thread(room, "Demo Group", kind="group")
        self.daemon.group_members[room] = [
            {"id": "wxid_demo_bob", "displayName": "Bob", "nickname": "Bob"},
            {"id": "wxid_demo_alex", "displayName": "Alex", "nickname": "Alex"},
            {"id": "wxid_demo_alice", "displayName": "Alice", "nickname": "Alice"},
            {"id": "wxid_demo_self", "displayName": "Me", "nickname": "Me"},
        ]
        self.daemon.add_message("gm1", room, "hello", sender="wxid_demo_bob", server="601")
        await self.event("gm1", room)
        chat = self.b.store.chat_for_thread(room)
        bob_tg_id = self.b.bot.sent[-1].id
        self.b.store.map_message(chat, "user", bob_tg_id, room, "gm1", "601")

        # 1) Reply to member message + /pat pats that sender with referenceMessageId
        await self.b.on_tg_message(tg_event(chat, 50, "/pat", reply_to=bob_tg_id))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "pat",
            "threadId": room,
            "userId": "wxid_demo_bob",
            "referenceMessageId": "gm1",
        })

        # 2) Unique keyword search executes immediately (strips leading @)
        await self.b.on_tg_message(tg_event(chat, 51, "/pat @Bob"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {"kind": "pat", "threadId": room, "userId": "wxid_demo_bob"})

        # 3) Multi-match search opens picker; clicking a member sends pat & deletes temp msgs
        await self.b.on_tg_message(tg_event(chat, 52, "/pat Al"))
        picker_msg = self.b.bot.sent[-1]
        self.assertIn("找到多个匹配", picker_msg.text)
        flat_btns = [b for row in picker_msg.kwargs["buttons"] for b in row]
        alex_btn = next(b for b in flat_btns if "Alex" in b.text)
        cb = _CallbackEvent(999, self._btn_data(alex_btn), chat_id=chat, msg_id=picker_msg.id)
        await self.b.on_bot_callback(cb)
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {"kind": "pat", "threadId": room, "userId": "wxid_demo_alex"})
        self.assertEqual(cb.answers[-1], ("已拍一拍", False))
        self.assertIn(52, self.b.user.deleted)
        self.assertIn(picker_msg.id, self.b.bot.deleted)
        self.assertIn("<i>我 拍了拍 Alex</i>", self.b.bot.sent[-1].text)

        # 4) Empty /pat in group shows picker with dedicated self-pat button
        await self.b.on_tg_message(tg_event(chat, 53, "/pat"))
        picker2 = self.b.bot.sent[-1]
        self.assertIn("拍一拍群成员", picker2.text)
        flat2 = [b for row in picker2.kwargs["buttons"] for b in row]
        self_btn = next(b for b in flat2 if "拍自己" in b.text)
        cb2 = _CallbackEvent(999, self._btn_data(self_btn), chat_id=chat, msg_id=picker2.id)
        await self.b.on_bot_callback(cb2)
        self.assertEqual(self.daemon.sends[-1][0], {"kind": "pat", "threadId": room, "userId": "wxid_demo_self"})

        # 5) Error handling: pat_reference_unavailable & needs_review
        self.daemon.send_error = (409, "pat_reference_unavailable")
        await self.b.on_tg_message(tg_event(chat, 54, "/pat Bob"))
        self.assertIn("对方在该会话暂无历史消息，无法拍一拍", self.b.bot.sent[-1].text)
        self.daemon.send_error = None

        self.daemon.send_state_override = {"state": "needs_review", "errorCode": "timeout"}
        await self.b.on_tg_message(tg_event(chat, 55, "/pat Bob"))
        self.assertIn("结果未知，请在手机上确认", self.b.bot.sent[-1].text)
        self.daemon.send_state_override = None

        # 6) WeCom group (@im.chatroom) supports patting a member (never patting the room ID)
        wecom = "demo_wecom@im.chatroom"
        self.daemon.add_thread(wecom, "WeCom Room", kind="group")
        self.daemon.group_members[wecom] = [{"id": "wxid_demo_bob", "displayName": "Bob", "nickname": "Bob"}]
        self.b.store.link(wecom, -8888, "WeCom Room")
        await self.b.on_tg_message(tg_event(-8888, 56, "/pat Bob"))
        self.assertEqual(self.daemon.sends[-1][0], {"kind": "pat", "threadId": wecom, "userId": "wxid_demo_bob"})

    async def test_jielong_start_pipe_multiline_and_validation(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        room = "demo_room@chatroom"
        self.daemon.add_thread(room, "Demo Group", kind="group")
        self.b.store.link(room, -6100, "Demo Group")

        # 1) Start with pipe syntax (title | entry | format | extra)
        await self.b.on_tg_message(tg_event(-6100, 10, "/jielong 周五聚餐 | 小明 1人 | 例：姓名+人数 | 周四截止"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "group_note",
            "threadId": room,
            "title": "周五聚餐",
            "text": "小明 1人",
            "format": "例：姓名+人数",
            "extra": "周四截止",
        })
        self.assertIn(10, self.b.user.deleted)
        posted = self.b.bot.sent[-1]
        self.assertIn("群接龙", posted.text)
        self.assertIn("周五聚餐", posted.text)
        self.assertIn("1. 小明 1人", posted.text)
        self.assertIn("例：姓名+人数", posted.text)
        self.assertIn("周四截止", posted.text)
        btns = posted.kwargs.get("buttons") or []
        self.assertEqual(len(btns), 1)
        self.assertEqual(btns[0][0].text, "➕ 参与接龙")
        self.assertTrue(self._btn_data(btns[0][0]).startswith(b"gnjoin:local-gn-"))

        # Echo suppression for our own group note send
        before_count = len(self.b.bot.sent)
        await self.event("local-gn-1", room)
        self.assertEqual(len(self.b.bot.sent), before_count)

        # 2) Start with multiline syntax (/jielong\n标题\n第一条\n示例)
        await self.b.on_tg_message(tg_event(-6100, 11, "/jielong\n周末徒步\n小红报名\n例：昵称"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "group_note",
            "threadId": room,
            "title": "周末徒步",
            "text": "小红报名",
            "format": "例：昵称",
        })

        # 3) Fullwidth pipe with empty format and non-empty extra
        await self.b.on_tg_message(tg_event(-6100, 12, "/jielong 团购｜阿强 2箱｜｜周日发货"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "group_note",
            "threadId": room,
            "title": "团购",
            "text": "阿强 2箱",
            "extra": "周日发货",
        })

        # 4) Empty /jielong shows usage guide + quick join buttons for recent group notes
        await self.b.on_tg_message(tg_event(-6100, 13, "/jielong"))
        help_msg = self.b.bot.sent[-1]
        self.assertIn("群接龙用法", help_msg.text)
        qbtns = [b.text for row in (help_msg.kwargs.get("buttons") or []) for b in row]
        self.assertTrue(any("参与「团购」" in t for t in qbtns))

        # 5) Validation: ]]> rejected; direct chat & @im.chatroom rejected locally
        sends_before = len(self.daemon.sends)
        await self.b.on_tg_message(tg_event(-6100, 14, "/jielong 标题 | bad]]>entry"))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertIn("不能包含", self.b.bot.sent[-1].text)

        self.b.store.link("wxid_demo_alice", -6101, "Alice")
        await self.b.on_tg_message(tg_event(-6101, 15, "/jielong 标题 | 第一条"))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertIn("仅普通微信群支持群接龙", self.b.bot.sent[-1].text)

        self.b.store.link("demo_wecom@im.chatroom", -6102, "WeCom Room")
        await self.b.on_tg_message(tg_event(-6102, 16, "/jielong 标题 | 第一条"))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertIn("仅普通微信群支持群接龙", self.b.bot.sent[-1].text)

    async def test_jielong_join_via_reply_and_button_flow(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        room = "demo_room@chatroom"
        self.daemon.add_thread(room, "Demo Group", kind="group")
        self.daemon.add_message(
            "gn_in_1",
            room,
            "团建报名\n1. 小明",
            type_=49,
            sender="wxid_demo_bob",
            server="701",
            appMessageType=53,
            summary={
                "kind": "group_note",
                "noteId": "note-701",
                "title": "团建报名",
                "format": "例：姓名 + 人数",
                "entries": [{"text": "小明 1人"}],
            },
        )
        await self.event("gn_in_1", room)
        chat = self.b.store.chat_for_thread(room)
        incoming_msg = self.b.bot.sent[-1]
        self.assertIn("团建报名", incoming_msg.text)
        join_btn = incoming_msg.kwargs["buttons"][0][0]
        self.assertEqual(join_btn.text, "➕ 参与接龙")
        self.assertEqual(self._btn_data(join_btn), b"gnjoin:gn_in_1")
        self.b.store.map_message(chat, "user", incoming_msg.id, room, "gn_in_1", "701")

        # 1) Join via replying `/jielong <entry>` directly to the Group Note message
        await self.b.on_tg_message(tg_event(chat, 20, "/jielong 小红 2人", reply_to=incoming_msg.id))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "group_note",
            "threadId": room,
            "joinMessageId": "gn_in_1",
            "text": "小红 2人",
        })
        self.assertNotIn("title", body)
        self.assertNotIn("format", body)
        self.assertNotIn("extra", body)
        updated_msg = self.b.bot.sent[-1]
        self.assertIn("共 2 条", updated_msg.text)
        self.assertIn("2. 小红 2人", updated_msg.text)
        self.assertEqual(updated_msg.kwargs["buttons"][0][0].text, "➕ 参与接龙")

        # 2) Durable button callback survives cleared UI tokens; rejects non-owner
        self.b._ui_tokens.clear()
        stranger_cb = _CallbackEvent(12345, self._btn_data(join_btn), chat_id=chat, msg_id=incoming_msg.id)
        await self.b.on_bot_callback(stranger_cb)
        self.assertTrue(stranger_cb.answers[-1][1])

        cb = _CallbackEvent(999, self._btn_data(join_btn), chat_id=chat, msg_id=incoming_msg.id)
        await self.b.on_bot_callback(cb)
        self.assertEqual(cb.answers[-1], ("请直接发送接龙内容", False))
        prompt_msg = self.b.bot.sent[-1]
        self.assertIn("参与群接龙", prompt_msg.text)
        self.assertIn("团建报名", prompt_msg.text)

        # Multiline text and ]]> keep wait active without forwarding to WeChat
        sends_before = len(self.daemon.sends)
        await self.b.on_tg_message(tg_event(chat, 21, "第一行\n第二行"))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertIn("仅支持单行文本", self.b.bot.sent[-1].text)

        await self.b.on_tg_message(tg_event(chat, 22, "含]]>非法"))
        self.assertEqual(len(self.daemon.sends), sends_before)
        self.assertIn("不能包含", self.b.bot.sent[-1].text)

        # Valid single-line text is consumed as Group Note join (NOT sent as kind="text")
        await self.b.on_tg_message(tg_event(chat, 23, "小刚 1人"))
        body, _ = self.daemon.sends[-1]
        self.assertEqual(body, {
            "kind": "group_note",
            "threadId": room,
            "joinMessageId": "gn_in_1",
            "text": "小刚 1人",
        })
        self.assertIn(23, self.b.user.deleted)
        self.assertIn(prompt_msg.id, self.b.bot.deleted)

        # 3) Empty `gnjoin:` fallback resolves join_message_id via store.wx_entry_for_tg; /cancel cleans prompt + cmd
        cb_empty = _CallbackEvent(999, b"gnjoin:", chat_id=chat, msg_id=incoming_msg.id)
        await self.b.on_bot_callback(cb_empty)
        prompt_for_cancel = self.b.bot.sent[-1]
        self.assertIn((chat, 0), self.b._jielong_wait)
        await self.b.on_tg_message(tg_event(chat, 24, "/cancel"))
        self.assertNotIn((chat, 0), self.b._jielong_wait)
        self.assertIn(24, self.b.user.deleted)
        self.assertIn(prompt_for_cancel.id, self.b.bot.deleted)

        # Normal message after /cancel forwards as plain text
        await self.b.on_tg_message(tg_event(chat, 25, "普通消息"))
        self.assertEqual(self.daemon.sends[-1][0], {"threadId": room, "text": "普通消息"})

        # 4) Cancel button on prompt clears wait and deletes prompt card directly (and original /jielong cmd)
        await self.b.on_tg_message(tg_event(chat, 27, "/jielong", reply_to=incoming_msg.id))
        prompt_from_cmd = self.b.bot.sent[-1]
        cancel_btn = prompt_from_cmd.kwargs["buttons"][0][0]
        cancel_cb = _CallbackEvent(999, self._btn_data(cancel_btn), chat_id=chat, msg_id=prompt_from_cmd.id)
        await self.b.on_bot_callback(cancel_cb)
        self.assertNotIn((chat, 0), self.b._jielong_wait)
        self.assertEqual(cancel_cb.answers[-1], ("已取消", False))
        self.assertIn(27, self.b.user.deleted)
        self.assertIn(prompt_from_cmd.id, self.b.bot.deleted)
        self.assertEqual(cancel_cb.edits, [])

        # 5) Error translation for group_note_send_pending
        self.daemon.send_error = (409, "group_note_send_pending")
        await self.b.on_tg_message(tg_event(chat, 26, "/jielong 小李 1人", reply_to=incoming_msg.id))
        self.assertIn("上一条群接龙还在发送中，请稍候再试", self.b.bot.sent[-1].text)
        self.daemon.send_error = None

    async def test_pat_and_jielong_menus_and_private_hints(self):
        from bridge.formatting import GROUP_BOT_COMMANDS, TOPIC_GROUP_BOT_COMMANDS

        self.assertIn("pat", [c for c, _ in GROUP_BOT_COMMANDS])
        self.assertIn("jielong", [c for c, _ in GROUP_BOT_COMMANDS])
        self.assertIn("pat", [c for c, _ in TOPIC_GROUP_BOT_COMMANDS])
        self.assertIn("jielong", [c for c, _ in TOPIC_GROUP_BOT_COMMANDS])

        replies: list[str] = []

        async def _reply(text, **_kw):
            replies.append(text)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/pat", reply=_reply))
        self.assertIn("/pat", replies[-1])
        await self.b.on_bot_command(SimpleNamespace(raw_text="/jielong", reply=_reply))
        self.assertIn("/jielong", replies[-1])

    async def test_rename_and_avatar_cleanup_commands_replies_and_service_msgs(self):
        from bridge.core import _extract_action_service_msg_ids

        # Unit checks for _extract_action_service_msg_ids edge cases.
        self.assertEqual(_extract_action_service_msg_ids(None, (types.MessageActionChatEditTitle,)), [])
        self.assertEqual(_extract_action_service_msg_ids(True, (types.MessageActionChatEditTitle,)), [])
        short_upd = types.UpdateShort(
            update=types.UpdateNewMessage(
                message=types.MessageService(
                    id=701, peer_id=types.PeerChat(501), date=None,
                    action=types.MessageActionChatEditTitle(title="X"),
                ),
                pts=1, pts_count=1,
            ),
            date=None,
        )
        self.assertEqual(
            _extract_action_service_msg_ids(short_upd, (types.MessageActionChatEditTitle,), chat_id=-501),
            [701],
        )
        self.assertEqual(
            _extract_action_service_msg_ids(short_upd, (types.MessageActionChatEditTitle,), chat_id=-999),
            [],
        )
        self.assertEqual(
            _extract_action_service_msg_ids(short_upd, (types.MessageActionChatEditPhoto,), chat_id=-501),
            [],
        )
        only_id = types.Updates(updates=[types.UpdateMessageID(id=702, random_id=1)], users=[], chats=[], date=None, seq=0)
        self.assertEqual(_extract_action_service_msg_ids(only_id, (types.MessageActionChatEditTitle,)), [702])
        wrong_svc_with_id = types.Updates(
            updates=[
                types.UpdateMessageID(id=703, random_id=1),
                types.UpdateNewMessage(
                    message=types.MessageService(
                        id=703, peer_id=types.PeerChat(501), date=None,
                        action=types.MessageActionChatCreate(title="G", users=[]),
                    ),
                    pts=1, pts_count=1,
                ),
            ],
            users=[], chats=[], date=None, seq=0,
        )
        self.assertEqual(
            _extract_action_service_msg_ids(wrong_svc_with_id, (types.MessageActionChatEditTitle,), chat_id=-501),
            [],
        )

        # Basic group: /rename (updated & unchanged) and /avatar delete service msg + cmd immediately,
        # and auto-delete the silent bot confirmation reply after TTL.
        self.b._cmd_notice_ttl = 0.01

        async def _upload(f, file_name=None):
            return ("uploaded", f.read())

        self.b.user.upload_file = _upload

        from unittest import mock

        self.daemon.add_thread("filehelper", "文件传输助手")
        self.daemon.add_message("m1", "filehelper", "hello")
        with mock.patch.object(self.b, "_init_chat", new=mock.AsyncMock()):
            await self.event("m1", "filehelper")
        chat = self.b.store.chat_for_thread("filehelper")

        # 1) /rename@mybot updates title, deletes title service message + command immediately, reply after TTL.
        self.daemon.threads["filehelper"]["displayName"] = "文件传输助手 v2"
        await self.b.on_tg_message(tg_event(chat, 101, "/rename@mybot"))
        title_svc_id = self.b.user.service_msg_ids[-1]
        self.assertIn(title_svc_id, self.b.user.deleted)
        self.assertIn(101, self.b.user.deleted)
        rename_reply = self.b.bot.sent[-1]
        self.assertIn("已更新群标题：文件传输助手 v2", rename_reply.text)
        self.assertTrue(rename_reply.kwargs.get("silent"))
        self.assertIsNone(rename_reply.kwargs.get("reply_to"))
        await asyncio.sleep(0.05)
        self.assertIn(rename_reply.id, self.b.bot.deleted)

        # 2) /title alias when title is unchanged (ChatNotModifiedError): still cleans up cmd + reply.
        self.b.user.edit_title_error = errors.ChatNotModifiedError(request=None)
        svc_before = len(self.b.user.service_msg_ids)
        await self.b.on_tg_message(tg_event(chat, 102, "/title"))
        self.b.user.edit_title_error = None
        self.assertEqual(len(self.b.user.service_msg_ids), svc_before)
        self.assertIn(102, self.b.user.deleted)
        unchanged_reply = self.b.bot.sent[-1]
        self.assertIn("群标题已是最新：文件传输助手 v2", unchanged_reply.text)
        await asyncio.sleep(0.05)
        self.assertIn(unchanged_reply.id, self.b.bot.deleted)

        # 3) /avatar@mybot updates photo, deletes photo service message + command immediately, reply after TTL.
        await self.b.on_tg_message(tg_event(chat, 103, "/avatar@mybot"))
        photo_svc_id = self.b.user.service_msg_ids[-1]
        self.assertIn(photo_svc_id, self.b.user.deleted)
        self.assertIn(103, self.b.user.deleted)
        avatar_reply = self.b.bot.sent[-1]
        self.assertEqual(avatar_reply.text, "已更新群头像")
        self.assertTrue(avatar_reply.kwargs.get("silent"))
        self.assertIsNone(avatar_reply.kwargs.get("reply_to"))
        await asyncio.sleep(0.05)
        self.assertIn(avatar_reply.id, self.b.bot.deleted)

        # 4) Failure cases must keep BOTH command and error reply visible.
        orig_avatar_op = self.daemon.avatar_op
        self.daemon.avatar_op = {"id": "av_fail", "state": "failed", "result": {"code": "avatar_not_advertised"}}
        await self.b.on_tg_message(tg_event(chat, 104, "/avatar"))
        self.daemon.avatar_op = orig_avatar_op
        err_avatar = self.b.bot.sent[-1]
        self.assertIn("没有拿到这个会话的微信头像", err_avatar.text)
        self.assertNotIn(104, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(err_avatar.id, self.b.bot.deleted)

        self.b.user.edit_title_error = errors.BadRequestError(request=None, message="CHAT_ADMIN_REQUIRED")
        await self.b.on_tg_message(tg_event(chat, 105, "/rename"))
        self.b.user.edit_title_error = None
        err_rename = self.b.bot.sent[-1]
        self.assertIn("无法同步群标题", err_rename.text)
        self.assertNotIn(105, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(err_rename.id, self.b.bot.deleted)

        # 5) Supergroup fallback: when user.delete_messages fails, bot deletes both service msg and command.
        super_chat = -1005000000001
        self.b.store.migrate_chat(chat, super_chat)
        orig_user_del = self.b.user.delete_messages

        async def _fail_user_del(cid, ids):
            raise RuntimeError("user delete denied")

        self.b.user.delete_messages = _fail_user_del
        self.daemon.threads["filehelper"]["displayName"] = "文件传输助手 Super"
        await self.b.on_tg_message(tg_event(super_chat, 201, "/rename"))
        super_title_svc = self.b.user.service_msg_ids[-1]
        self.assertIn(super_title_svc, self.b.bot.deleted)
        self.assertIn(201, self.b.bot.deleted)
        super_reply = self.b.bot.sent[-1]
        self.assertIn("已更新群标题：文件传输助手 Super", super_reply.text)
        await asyncio.sleep(0.05)
        self.assertIn(super_reply.id, self.b.bot.deleted)

        await self.b.on_tg_message(tg_event(super_chat, 202, "/avatar"))
        super_photo_svc = self.b.user.service_msg_ids[-1]
        self.assertNotEqual(super_photo_svc, super_title_svc)
        self.assertIn(super_photo_svc, self.b.bot.deleted)
        self.assertIn(202, self.b.bot.deleted)
        super_av_reply = self.b.bot.sent[-1]
        self.assertEqual(super_av_reply.text, "已更新群头像")
        await asyncio.sleep(0.05)
        self.assertIn(super_av_reply.id, self.b.bot.deleted)
        self.b.user.delete_messages = orig_user_del

        # 6) Basic group where user delete fails (and bot cannot delete user's message):
        #    bot still sends reply quoting paired bot-side msg id and auto-deletes its own reply after TTL.
        self.daemon.add_thread("wxid_fallback", "Fallback")
        self.daemon.add_message("m_fb", "wxid_fallback", "hi")
        await self.event("m_fb", "wxid_fallback")
        fb_chat = self.b.store.chat_for_thread("wxid_fallback")
        self.b._record_user_bot_pair(fb_chat, 301, 4301)
        self.b.user.delete_messages = _fail_user_del
        orig_bot_del = self.b.bot.delete_messages

        async def _fail_cmd_bot_del(cid, ids):
            if 4301 in ids:
                raise RuntimeError("bot cannot delete user msg")
            await orig_bot_del(cid, ids)

        self.b.bot.delete_messages = _fail_cmd_bot_del
        self.daemon.threads["wxid_fallback"]["displayName"] = "Fallback New"
        await self.b.on_tg_message(tg_event(fb_chat, 301, "/rename"))
        fb_reply = self.b.bot.sent[-1]
        self.assertEqual(fb_reply.kwargs.get("reply_to"), 4301)
        self.assertNotIn(4301, self.b.bot.deleted)
        # Service message id from user-side basic group must NEVER be sent to bot.delete_messages.
        fb_svc = self.b.user.service_msg_ids[-1]
        self.assertNotIn(fb_svc, self.b.bot.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(fb_reply.id, self.b.bot.deleted)
        self.b.user.delete_messages = orig_user_del
        self.b.bot.delete_messages = orig_bot_del

    async def test_group_link_and_picker_cancel_auto_cleanup(self):
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b._cmd_notice_ttl = 0.01
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")

        # 1) Direct exact `/link wxid_alice` in group deletes cmd immediately and auto-deletes confirmation.
        direct_ev = tg_event(-910, 401, "/link wxid_alice")
        direct_ev.is_private = False
        direct_ev.chat = SimpleNamespace(title="Direct Link Group")
        await self.b.on_tg_unlinked_command(direct_ev)
        self.assertEqual(self.b.store.thread_for_chat(-910), "wxid_alice")
        self.assertIn(401, self.b.user.deleted)
        direct_reply = self.b.bot.sent[-1]
        self.assertIn("已将当前群绑定到微信会话", direct_reply.text)
        self.assertTrue(direct_reply.kwargs.get("silent"))
        await asyncio.sleep(0.05)
        self.assertIn(direct_reply.id, self.b.bot.deleted)

        # 2) Picker `/link Bob` in group deletes cmd immediately and auto-deletes confirmation after TTL.
        await self.b.on_tg_message(tg_event(-910, 402, "/link Bob"))
        picker = self.b.bot.sent[-1]
        bob_btn = picker.kwargs["buttons"][0][0]
        cb_bind = _CallbackEvent(999, self._btn_data(bob_btn), chat_id=-910, msg_id=picker.id)
        await self.b.on_bot_callback(cb_bind)
        self.assertEqual(self.b.store.thread_for_chat(-910), "wxid_bob")
        self.assertIn(402, self.b.user.deleted)
        self.assertIn("已将当前群绑定到微信会话", cb_bind.edits[-1][0])
        await asyncio.sleep(0.05)
        self.assertIn(picker.id, self.b.bot.deleted)

        # 3) Clicking "❌ 取消" on in-group `/link` picker deletes BOTH command and picker immediately.
        await self.b.on_tg_message(tg_event(-910, 403, "/link Alice"))
        picker2 = self.b.bot.sent[-1]
        cancel_btn = picker2.kwargs["buttons"][-1][0]
        cb_cancel = _CallbackEvent(999, self._btn_data(cancel_btn), chat_id=-910, msg_id=picker2.id)
        await self.b.on_bot_callback(cb_cancel)
        self.assertIn(403, self.b.user.deleted)
        self.assertIn(picker2.id, self.b.bot.deleted)
        self.assertEqual(cb_cancel.edits, [])
        self.assertEqual(cb_cancel.answers[-1], ("已取消", False))

        # 4) Clicking "❌ 取消" on in-group `/pat` picker deletes BOTH command and picker immediately.
        room = "demo_cancel_room@chatroom"
        self.daemon.add_thread(room, "Cancel Room", kind="group")
        self.daemon.group_members[room] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob"},
        ]
        self.b.store.link(room, -911, "Cancel Room")
        await self.b.on_tg_message(tg_event(-911, 404, "/pat"))
        pat_picker = self.b.bot.sent[-1]
        pat_cancel_btn = pat_picker.kwargs["buttons"][-1][0]
        cb_pat_cancel = _CallbackEvent(999, self._btn_data(pat_cancel_btn), chat_id=-911, msg_id=pat_picker.id)
        await self.b.on_bot_callback(cb_pat_cancel)
        self.assertIn(404, self.b.user.deleted)
        self.assertIn(pat_picker.id, self.b.bot.deleted)
        self.assertEqual(cb_pat_cancel.edits, [])

    async def test_temporary_query_commands_auto_cleanup_after_60s_panel_ttl(self):
        self.assertEqual(self.b._panel_notice_ttl, 60.0)
        self.b._panel_notice_ttl = 0.01
        self.b.wx_ready = True
        room = "query_room@chatroom"
        self.daemon.add_thread(room, "Query Room", kind="group")
        self.daemon.group_members[room] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob"},
        ]
        self.b.store.link(room, -920, "Query Room")

        for mid, cmd_text in ((501, "/wx"), (502, "/help"), (503, "/members"), (504, "/at bob")):
            await self.b.on_tg_message(tg_event(-920, mid, cmd_text))
            reply = self.b.bot.sent[-1]
            self.assertIn(mid, self.b.user.deleted)
            self.assertTrue(reply.kwargs.get("silent"))
            await asyncio.sleep(0.05)
            self.assertIn(reply.id, self.b.bot.deleted)

        # Error from /members in a direct chat stays visible.
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -921, "Alice")
        await self.b.on_tg_message(tg_event(-921, 505, "/members"))
        err_reply = self.b.bot.sent[-1]
        self.assertIn("只有在微信群聊里", err_reply.text)
        self.assertNotIn(505, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(err_reply.id, self.b.bot.deleted)

    async def test_private_persistent_bottom_keyboard_and_text_fallback(self):
        from telethon.tl import types as tl_types

        from bridge.webapp import WebApp

        self.b.owner_id = 999
        self.b.tg_ready.set()
        self.b.wx_ready = True

        # 1) Without WebApp (or non-HTTPS WebApp), keyboard uses plain text buttons
        kb_plain = self.b._private_keyboard()
        self.assertIsInstance(kb_plain, tl_types.ReplyKeyboardMarkup)
        self.assertTrue(kb_plain.resize)
        self.assertTrue(kb_plain.persistent)
        self.assertEqual([b.text for b in kb_plain.rows[0].buttons], ["朋友圈", "通讯录", "我"])
        self.assertTrue(all(isinstance(b.type, tl_types.ButtonTypeDefault) for b in kb_plain.rows[0].buttons))
        self.assertGreater(len(bytes(kb_plain)), 0)

        self.b.web_app = WebApp(self.b, "http://127.0.0.1:8780", "127.0.0.1:0", "app")
        try:
            kb_http = self.b._private_keyboard()
            self.assertTrue(all(isinstance(b.type, tl_types.ButtonTypeDefault) for b in kb_http.rows[0].buttons))
        finally:
            self.b.web_app = None

        # 2) With HTTPS WebApp, keyboard uses ButtonTypeSimpleWebView with HMAC-signed URLs
        self.b.web_app = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "app")
        try:
            kb_wa = self.b._private_keyboard()
            self.assertTrue(kb_wa.resize)
            self.assertTrue(kb_wa.persistent)
            btns = kb_wa.rows[0].buttons
            self.assertEqual([b.text for b in btns], ["朋友圈", "通讯录", "我"])
            self.assertTrue(all(isinstance(b.type, tl_types.ButtonTypeSimpleWebView) for b in btns))
            self.assertTrue(btns[0].type.url.startswith("https://example.com/wxcall/moments/feed?sig="))
            self.assertTrue(btns[1].type.url.startswith("https://example.com/wxcall/directory/main?sig="))
            self.assertTrue(btns[2].type.url.startswith("https://example.com/wxcall/me/self?sig="))
            self.assertGreater(len(bytes(kb_wa)), 0)

            # /start, /help, /status in private chat attach the persistent bottom keyboard
            replies: list[tuple[str, dict]] = []

            async def fake_reply(text, **kw):
                replies.append((text, kw))

            for cmd_text in ("/start", "/help", "/status"):
                await self.b.on_bot_command(SimpleNamespace(raw_text=cmd_text, reply=fake_reply))
                self.assertIsInstance(replies[-1][1].get("buttons"), tl_types.ReplyKeyboardMarkup)
        finally:
            self.b.web_app = None

        # 3) Text-button fallback in on_bot_private dispatches 朋友圈 / 通讯录 / 我 cleanly
        called: list[str] = []

        async def rec_moments(ev, arg=""):
            called.append("moments")

        async def rec_contacts(ev, arg=""):
            called.append("contacts")

        async def rec_me(ev, arg=""):
            called.append("me")

        orig_m, orig_c, orig_me = self.b.cmd_moments, self.b.cmd_contacts, self.b.cmd_me
        self.b.cmd_moments = rec_moments
        self.b.cmd_contacts = rec_contacts
        self.b.cmd_me = rec_me
        try:
            priv_replies: list[tuple[str, dict]] = []

            async def p_reply(text, **kw):
                priv_replies.append((text, kw))

            for txt in ("朋友圈", "通讯录", "我"):
                ev = SimpleNamespace(
                    sender_id=999, chat_id=999, raw_text=txt, message=SimpleNamespace(), reply=p_reply,
                )
                await self.b.on_bot_private(ev)
            self.assertEqual(called, ["moments", "contacts", "me"])
        finally:
            self.b.cmd_moments, self.b.cmd_contacts, self.b.cmd_me = orig_m, orig_c, orig_me

    async def test_start_and_help_distinct_and_valid_html(self):
        from telethon.extensions import html as tl_html
        from telethon.tl import types as tl_types

        from bridge.formatting import (
            GROUP_HELP,
            HELP,
            TG_TEXT_LIMIT,
            TOPIC_GROUP_HELP,
            TOPIC_HELP,
            format_help,
            format_start,
        )
        from bridge.tghtml import HTML as TG_HTML
        from bridge.webapp import WebApp

        self.b.owner_id = 999
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.wx_state = "online"
        self.b.wx.account = "wxid_demo"
        self.b.store.link("wxid_alice", -501, "Alice")

        replies: list[tuple[str, dict]] = []

        async def fake_reply(text, **kw):
            replies.append((text, kw))

        # 1) Plain mode: /start is concise and distinct from /help, shows live status, keeps bottom keyboard
        await self.b.on_bot_command(SimpleNamespace(raw_text="/start", reply=fake_reply))
        start_plain, start_kw = replies[-1]
        await self.b.on_bot_command(SimpleNamespace(raw_text="/help", reply=fake_reply))
        help_plain, help_kw = replies[-1]

        self.assertNotEqual(start_plain, help_plain)
        self.assertLess(len(start_plain), len(help_plain))
        self.assertIn("已连接 1 个会话", start_plain)
        self.assertIn("wxid_demo", start_plain)
        self.assertIn("<code>/help</code>", start_plain)
        self.assertIn("<code>/status</code>", start_plain)
        self.assertNotIn("底部快捷栏", start_plain)
        self.assertIsInstance(start_kw.get("buttons"), tl_types.ReplyKeyboardMarkup)
        self.assertIsInstance(help_kw.get("buttons"), tl_types.ReplyKeyboardMarkup)

        # 2) WebApp mode: /start highlights bottom bar and /info; /help uses expandable group commands
        self.b.web_app = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "app")
        try:
            await self.b.on_bot_command(SimpleNamespace(raw_text="/start", reply=fake_reply))
            start_wa, _ = replies[-1]
            await self.b.on_bot_command(SimpleNamespace(raw_text="/help", reply=fake_reply))
            help_wa, _ = replies[-1]
            self.assertNotEqual(start_wa, help_wa)
            self.assertLess(len(start_wa), len(help_wa))
            self.assertIn("底部快捷栏", start_wa)
            self.assertIn("朋友圈 / 通讯录 / 我", start_wa)
            self.assertNotIn("朋友圈 / 通讯录 / 收藏夹", start_wa)
            self.assertIn("<code>/info</code>", start_wa)
            self.assertIn("底部快捷栏", help_wa)
            self.assertIn("朋友圈 / 通讯录 / 我", help_wa)
            self.assertNotIn("朋友圈 / 通讯录 / 收藏夹", help_wa)
        finally:
            self.b.web_app = None

        # 3) format_start covers topics (with/without forum_ready) and bot_only modes cleanly
        start_topics_unready = format_start(
            topics=True, web_app=True, wx_state="在线", linked_count=0, forum_ready=False,
        )
        self.assertIn("话题模式", start_topics_unready)
        self.assertIn("<code>/forum</code>", start_topics_unready)
        start_topics_ready = format_start(
            topics=True, web_app=False, wx_state="在线", linked_count=3, forum_ready=True,
        )
        self.assertNotIn("<code>/forum</code>", start_topics_ready)
        start_bot_only = format_start(
            topics=False, bot_only=True, web_app=True, wx_state="未登录（发 /wxlogin）", linked_count=0,
        )
        self.assertIn("群组模式（仅机器人）", start_bot_only)
        self.assertIn("未登录（发 /wxlogin）", start_bot_only)

        # 4) Every /start and /help variant parses cleanly in Telethon and tghtml within Telegram's limit
        for tmpl in (HELP, GROUP_HELP, TOPIC_HELP, TOPIC_GROUP_HELP):
            for web_app in (True, False):
                rendered = format_help(tmpl, web_app=web_app)
                plain, ents = tl_html.parse(rendered)
                self.assertLess(len(plain), TG_TEXT_LIMIT)
                self.assertNotIn("<", plain)
                self.assertNotIn(">", plain)
                plain2, _ = TG_HTML.parse(rendered)
                self.assertEqual(plain, plain2)
                if tmpl in (HELP, TOPIC_HELP):
                    self.assertTrue(
                        any(
                            isinstance(e, tl_types.MessageEntityBlockquote) and getattr(e, "collapsed", False)
                            for e in ents
                        ),
                        f"Expected expandable blockquote in private help (web_app={web_app})",
                    )

        for rendered in (start_plain, start_wa, start_topics_unready, start_topics_ready, start_bot_only):
            plain, ents = tl_html.parse(rendered)
            self.assertLess(len(plain), TG_TEXT_LIMIT)
            self.assertNotIn("<", plain)
            self.assertNotIn(">", plain)
            plain2, _ = TG_HTML.parse(rendered)
            self.assertEqual(plain, plain2)
            self.assertTrue(any(isinstance(e, tl_types.MessageEntityBlockquote) for e in ents))

    async def test_deep_html_note_utf16_chunking_channels_tags_and_tghtml_guards(self):
        import time
        from unittest import mock
        from telethon import types as tl_types
        from bridge import favorites, formatting, tghtml

        # 1) Deeply nested WeNoteHtmlFile parses iteratively without RecursionError and caps AST depth <= 64
        depth = 1500
        deep_html = ("<div>" * depth) + "深层笔记内容" + ("</div>" * depth)
        parsed_note = favorites.parse_fav_note_html(deep_html, [])
        self.assertEqual(parsed_note["plainText"], "深层笔记内容")
        self.assertTrue(parsed_note["hasVisibleContent"])
        max_depth = 0
        stack = [(parsed_note["nodes"], 1)]
        while stack:
            nodes, d = stack.pop()
            for n in nodes:
                if n.get("type") == "el":
                    max_depth = max(max_depth, d)
                    stack.append((n.get("children") or [], d + 1))
        self.assertLessEqual(max_depth, favorites._NOTE_HTML_MAX_DEPTH)

        # 2) format_chat_history_chunks budgets by UTF-16 code units (astral emojis count as 2)
        items = [
            formatting.ChatHistoryItem(sender="Alice", text="😀" * 1200),
            formatting.ChatHistoryItem(sender="Bob", text="🎉" * 1200),
        ]
        hist = formatting.ParsedChatHistory(title="表情记录", items=items)
        chunks = formatting.format_chat_history_chunks(hist, limit=formatting.TG_TEXT_LIMIT)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            plain, _ = tghtml.HTML.parse(ch)
            self.assertLessEqual(tghtml.utf16_len(plain), formatting.TG_TEXT_LIMIT)

        # 3) _send_members splits by UTF-16 code units so astral emoji names never exceed 4096 UTF-16 units
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.bot.sent.clear()
        emoji_members = [
            {"id": f"wxid_m{i}", "displayName": f"{'🚀' * 25}{i}", "nickname": f"m{i}"}
            for i in range(80)
        ]
        with mock.patch.object(self.b.wx, "group_members", new=mock.AsyncMock(return_value=emoji_members)):
            await self.b._send_members(-5001, None, "grp@chatroom", "")
        self.assertGreaterEqual(len(self.b.bot.sent), 2)
        for sent in self.b.bot.sent:
            plain, _ = tghtml.HTML.parse(sent.text)
            self.assertLessEqual(tghtml.utf16_len(plain), formatting.TG_TEXT_LIMIT)

        # 4) _split_channels_trailing_tags is linear-time (no O(N^2) regex backtracking)
        t0 = time.monotonic()
        adv = " #a" * 2000 + " !"
        self.assertEqual(formatting._split_channels_trailing_tags(adv), (adv, ""))
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(formatting._split_channels_trailing_tags("正文内容 #标签1 #标签2  "), ("正文内容", "#标签1 #标签2"))

        # 5) tghtml validates tg_time fmt and keeps _open_tags balanced on invalid <tg-time unix="bad">
        self.assertEqual(tghtml.tg_time(1700000000, "12:00", "dt"), '<tg-time unix="1700000000" format="dt">12:00</tg-time>')
        with self.assertRaises(ValueError):
            tghtml.tg_time(1700000000, "12:00", 't" onclick="x')
        plain_ok, ents_ok = tghtml.HTML.parse('<b>前<tg-time unix="notanint">12:00</tg-time>后</b>')
        self.assertEqual(plain_ok, "前12:00后")
        self.assertEqual(len(ents_ok), 1)
        self.assertIsInstance(ents_ok[0], tl_types.MessageEntityBold)
        self.assertEqual((ents_ok[0].offset, ents_ok[0].length), (0, len("前12:00后")))
