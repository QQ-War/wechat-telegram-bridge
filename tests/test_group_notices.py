"""Tests for WeChat group system notices (Plan A: group.updated diff + Plan B: type 10002 / sysmsgtemplate)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from bridge.formatting import format_wx_body
from tests.fakes import FakeBot, FakeUser
from tests.test_groups import GroupDaemon


def _make_cfg(tmpdir: str, *, mode: str = "groups", group_system_notices: bool = True,
              forward_outgoing: bool = True) -> Config:
    return Config(
        wechat=WeChatConfig(base_url="http://mock", token="tok", account=""),
        telegram=TelegramConfig(api_id=1, api_hash="h", bot_token="123:ABC"),
        bridge=BridgeConfig(
            data_dir=tmpdir,
            mode=mode,
            forum_chat=-1009990001 if mode == "topics" else 0,
            forward_outgoing=forward_outgoing,
            sync_avatar=False,
            call_notifications=False,
            group_system_notices=group_system_notices,
        ),
        path=Path(tmpdir) / "config.toml",
    )


INVITE_SYSMSG_XML = (
    '<sysmsg type="sysmsgtemplate">'
    '<sysmsgtemplate>'
    '<content_template type="tmpl_type_profile">'
    '<plain><![CDATA[]]></plain>'
    '<template><![CDATA["$username$"邀请"$names$"加入了群聊]]></template>'
    '<link_list>'
    '<link name="username" type="link_profile">'
    '<memberlist><member><username><![CDATA[wxid_alice]]></username>'
    '<nickname><![CDATA[Alice]]></nickname></member></memberlist>'
    '</link>'
    '<link name="names" type="link_profile">'
    '<memberlist>'
    '<member><username><![CDATA[wxid_bob]]></username><nickname><![CDATA[Bob]]></nickname></member>'
    '<member><username><![CDATA[wxid_carol]]></username><nickname><![CDATA[Carol]]></nickname></member>'
    '</memberlist>'
    '<separator><![CDATA[、]]></separator>'
    '</link>'
    '</link_list>'
    '</content_template>'
    '</sysmsgtemplate>'
    '</sysmsg>'
)


class PlanBSystemNoticeFormattingTests(unittest.TestCase):
    def test_sysmsgtemplate_xml_parses_with_resolve_name_and_group_prefix(self):
        from bridge.formatting import parse_wx_system_text

        def resolver(uid: str) -> str:
            return {"wxid_alice": "爱丽丝"}.get(uid, "")

        text = parse_wx_system_text(f"wxid_alice:\n{INVITE_SYSMSG_XML}", resolve_name=resolver)
        self.assertEqual(text, '"爱丽丝"邀请"Bob、Carol"加入了群聊')

        html_out = format_wx_body({"type": 10002, "body": INVITE_SYSMSG_XML}, resolve_name=resolver)
        self.assertEqual(html_out, '<i>&quot;爱丽丝&quot;邀请&quot;Bob、Carol&quot;加入了群聊</i>')

    def test_sysmsgtemplate_plain_fallback_and_internal_control_ignored(self):
        from bridge.formatting import parse_wx_system_text

        plain_xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate>'
            '<content_template type="tmpl_type_profile">'
            '<plain><![CDATA[张三修改群名为“研发一群”]]></plain>'
            '<template><![CDATA[]]></template>'
            '</content_template></sysmsgtemplate></sysmsg>'
        )
        self.assertEqual(parse_wx_system_text(plain_xml), "张三修改群名为“研发一群”")

        for ctrl in (
            '<sysmsg type="dynacfg"><dynacfg/></sysmsg>',
            '<sysmsg type="ClientCheckGetExtInfo"><ClientCheckGetExtInfo><Basic>1</Basic></ClientCheckGetExtInfo></sysmsg>',
            '<!DOCTYPE sysmsg [<!ENTITY x "boom">]><sysmsg type="sysmsgtemplate"/>',
        ):
            self.assertEqual(parse_wx_system_text(ctrl), "")
            self.assertEqual(format_wx_body({"type": 10002, "body": ctrl}), "")

    def test_type_10000_strips_wechat_inline_link_tags(self):
        raw = '你邀请<a href="weixin://contacts/profile/">张三</a>加入了群聊'
        html_out = format_wx_body({"type": 10000, "body": raw})
        self.assertEqual(html_out, "<i>你邀请张三加入了群聊</i>")

        custom_link = '你已添加了<_wc_custom_link_ href="weixin://x">李四</_wc_custom_link_>，现在可以开始聊天了。'
        self.assertEqual(
            format_wx_body({"type": 10000, "body": custom_link}),
            "<i>你已添加了李四，现在可以开始聊天了。</i>",
        )

    def test_config_env_toggle_for_group_system_notices(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.toml")
            env = {
                "TG_BOT_TOKEN": "123:ABC",
                "WECHAT_TOKEN": "tok",
                "GROUP_SYSTEM_NOTICES": "false",
            }
            cfg = load_config(cfg_path, environ=env)
            self.assertFalse(cfg.bridge.group_system_notices)
            env["GROUP_SYSTEM_NOTICES"] = "true"
            cfg2 = load_config(cfg_path, environ=env)
            self.assertTrue(cfg2.bridge.group_system_notices)


class GroupSystemNoticesBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def _make_bridge(self, tmpdir: str, *, mode: str = "groups",
                           group_system_notices: bool = True, forward_outgoing: bool = False):
        cfg = _make_cfg(
            tmpdir,
            mode=mode,
            group_system_notices=group_system_notices,
            forward_outgoing=forward_outgoing,
        )
        daemon = GroupDaemon()
        bot = FakeBot()
        user = FakeUser() if mode == "groups" else None
        b = Bridge(cfg, user_client=user, bot_client=bot)
        await b.wx.http.aclose()
        b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        b.wx._read_retry_delays = ()
        b.wx._poll_initial_delay = 0.0
        b.wx._avatar_poll_interval = 0.0
        b._bot_pair_wait = 0.0
        b.bot_input = object()
        b.bot_me = SimpleNamespace(id=777, username="mybot")
        b.owner_id = 999
        b.wx_ready = True
        b.tg_ready.set()
        b._self_wxid = "wxid_me"
        b.since = 0.0
        await b.wx.resolve_account()
        return b, daemon, bot

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.b, self.daemon, self.bot = await self._make_bridge(self.tmp.name)
        self.room = "1001@chatroom"
        self.daemon.add_group(self.room, "研发讨论群", isInGroup=True, memberCount=2)
        self.daemon.group_members[self.room] = [
            {"id": "wxid_me", "displayName": "我自己"},
            {"id": "wxid_alice", "displayName": "爱丽丝"},
        ]
        self.b.store.link(self.room, -5001, "👥 研发讨论群")

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_type_10002_sysmsgtemplate_forwarded_even_when_outgoing_and_control_skipped(self):
        self.daemon.add_message(
            "m_sys_invite", self.room, INVITE_SYSMSG_XML,
            type_=10002, direction="outgoing", sender=None, server="8001",
        )
        self.daemon.add_message(
            "m_sys_ctrl", self.room, '<sysmsg type="dynacfg"><dynacfg/></sysmsg>',
            type_=10002, direction="incoming", sender=None, server="8002",
        )

        await self.b.handle_event({"kind": "message.committed", "data": {
            "messageId": "m_sys_invite", "threadId": self.room, "origin": "live", "direction": "outgoing",
        }})
        await self.b.handle_event({"kind": "message.committed", "data": {
            "messageId": "m_sys_ctrl", "threadId": self.room, "origin": "live", "direction": "incoming",
        }})

        sent = [m for m in self.bot.sent if m.chat == -5001]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].text, '<i>&quot;Alice&quot;邀请&quot;Bob、Carol&quot;加入了群聊</i>')
        self.assertTrue(sent[0].kwargs.get("silent"))

    async def test_group_updated_baseline_then_join_leave_rename_and_dedup(self):
        # 1) First group.updated establishes baseline silently without emitting any false notice
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        self.assertEqual([m for m in self.bot.sent if m.chat == -5001], [])

        # 2) Members join & leave + group renamed -> single combined silent italic notice
        self.daemon.groups[self.room]["name"] = "核心研发群"
        self.daemon.groups[self.room]["displayName"] = "核心研发群"
        self.daemon.threads[self.room]["displayName"] = "核心研发群"
        self.daemon.group_members[self.room] = [
            {"id": "wxid_me", "displayName": "我自己"},
            {"id": "wxid_bob", "displayName": "鲍勃"},
            {"id": "wxid_carol", "displayName": "卡罗尔"},
        ]
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})

        sent = [m for m in self.bot.sent if m.chat == -5001]
        self.assertEqual(len(sent), 1)
        text = sent[0].text
        self.assertIn("鲍勃、卡罗尔 加入了群聊", text)
        self.assertIn("爱丽丝 离开了群聊", text)
        self.assertIn("群名称已修改为「核心研发群」", text)
        self.assertTrue(sent[0].kwargs.get("silent"))

        # 3) Repeating the same group.updated produces no duplicate notice
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        self.assertEqual(len([m for m in self.bot.sent if m.chat == -5001]), 1)

    async def test_group_updated_guards_silent_sources_unbridged_empty_and_self_left(self):
        # Establish baseline
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})

        # 1) native_mutation updates snapshot silently without sending notices
        self.daemon.group_members[self.room].append({"id": "wxid_dave", "displayName": "大卫"})
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "native_mutation", "action": "add_members", "membersRefreshed": True,
        }})
        self.assertEqual([m for m in self.bot.sent if m.chat == -5001], [])

        # Confirm snapshot was updated so a subsequent live event doesn't re-announce Dave
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        self.assertEqual([m for m in self.bot.sent if m.chat == -5001], [])

        # 2) Empty member list returned transiently must NOT report everyone as having left
        self.daemon.group_members[self.room] = []
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        self.assertEqual([m for m in self.bot.sent if m.chat == -5001], [])

        # 3) Unbridged group never fetches members or sends notices
        from unittest.mock import AsyncMock, patch
        unbridged = "2002@chatroom"
        self.daemon.add_group(unbridged, "未桥接群", isInGroup=True, memberCount=2)
        self.daemon.group_members[unbridged] = [{"id": "wxid_me", "displayName": "我"}]
        with patch.object(self.b.wx, "group_members", new=AsyncMock(return_value=[])) as gm_mock:
            await self.b.handle_event({"kind": "group.updated", "data": {
                "groupId": unbridged, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
            }})
            gm_mock.assert_not_awaited()

        # 3b) Oversized group (>500 members) skips full roster fetch
        big_room = "2003@chatroom"
        self.daemon.add_group(big_room, "超大群", isInGroup=True, memberCount=600)
        self.b.store.link(big_room, -5003, "👥 超大群")
        with patch.object(self.b.wx, "group_members", new=AsyncMock(return_value=[])) as gm_big:
            await self.b.handle_event({"kind": "group.updated", "data": {
                "groupId": big_room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
            }})
            gm_big.assert_not_awaited()

        # 4) Self no longer in group (isInGroup=False) sends a one-time notice and does not repeat
        self.daemon.groups[self.room]["isInGroup"] = False
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        sent = [m for m in self.bot.sent if m.chat == -5001]
        self.assertEqual(len(sent), 1)
        self.assertIn("已退出该群聊", sent[0].text)
        await self.b.handle_event({"kind": "group.updated", "data": {
            "groupId": self.room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
        }})
        self.assertEqual(len([m for m in self.bot.sent if m.chat == -5001]), 1)

    async def test_seed_group_snapshots_and_topics_mode_routing(self):
        tmp2 = tempfile.TemporaryDirectory()
        b2 = None
        try:
            b2, daemon2, bot2 = await self._make_bridge(tmp2.name, mode="topics")
            room = "3003@chatroom"
            daemon2.add_group(room, "话题测试群", isInGroup=True, memberCount=2)
            daemon2.group_members[room] = [
                {"id": "wxid_me", "displayName": "我"},
                {"id": "wxid_a", "displayName": "甲"},
            ]
            b2.store.link_topic(room, -1009990001, 42, "👥 话题测试群")

            seeded = await b2.seed_group_snapshots()
            self.assertEqual(seeded, 1)

            daemon2.group_members[room].append({"id": "wxid_b", "displayName": "乙"})
            await b2.handle_event({"kind": "group.updated", "data": {
                "groupId": room, "source": "remote_sync", "origin": "live", "membersRefreshed": True,
            }})
            sent = [m for m in bot2.sent if m.chat == -1009990001]
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0].kwargs.get("reply_to"), 42)
            self.assertIn("乙 加入了群聊", sent[0].text)
        finally:
            if b2 is not None:
                await b2.close()
                b2.store.db.close()
            tmp2.cleanup()

    async def test_seed_group_snapshots_in_groups_mode_reads_linked_threads(self):
        # Also include a non-group DM in threads to ensure only @chatroom threads are seeded.
        self.b.store.link("wxid_alice", -5002, "爱丽丝")
        seeded = await self.b.seed_group_snapshots()
        self.assertEqual(seeded, 1)
        snap = self.b._load_group_snapshot(self.room)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["name"], "研发讨论群")
        self.assertEqual(set(snap["members"].keys()), {"wxid_me", "wxid_alice"})
        self.assertIsNone(self.b._load_group_snapshot("wxid_alice"))


if __name__ == "__main__":
    unittest.main()
