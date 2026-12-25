"""WeChat Group Info & Management Mini App tests."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.moments import _MOMENTS_OPEN_PROMPT
from bridge.webapp import WebApp
from tests.fakes import AVATAR, FakeBot, FakeUser, tg_event
from tests.test_groups import GroupDaemon

ROOM = "42@chatroom"
WECOM_ROOM = "88@im.chatroom"
OWNER = "wxid_owner"
ADMIN = "wxid_me"
ALICE = "wxid_alice"
BOB = "wxid_bob"
CAROL = "wxid_carol"


def _btn_url(btn) -> str | None:
    return getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", None)


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class GroupWebDaemon(GroupDaemon):
    def __init__(self):
        super().__init__()
        self.http_calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.http_calls.append((request.method, request.url.path))
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        m = request.method
        resp = super().handler(request)
        if resp.status_code == 202 and rest and rest[0] == "groups" and self.op.get("state") == "succeeded":
            body = json.loads(request.content) if request.content else {}
            rid = rest[1] if len(rest) >= 2 else ""
            if len(rest) == 2 and m == "PATCH" and isinstance(body, dict) and "name" in body and rid in self.groups:
                self.groups[rid]["name"] = body["name"]
                self.groups[rid]["displayName"] = self.groups[rid].get("remark") or body["name"]
            elif len(rest) == 3 and rest[2] == "leave" and m == "POST" and rid in self.groups:
                self.groups[rid]["isInGroup"] = False
            elif len(rest) == 3 and rest[2] == "members" and m == "POST" and rid in self.group_members:
                for uid in body.get("members") or []:
                    if not any(x.get("id") == uid for x in self.group_members[rid]):
                        c = self.contacts.get(uid) or {"id": uid, "displayName": uid}
                        self.group_members[rid].append({"id": uid, "displayName": c.get("displayName") or uid})
            elif len(rest) == 3 and rest[2] == "members" and m == "DELETE" and rid in self.group_members:
                gone = set(body.get("members") or [])
                self.group_members[rid] = [x for x in self.group_members[rid] if x.get("id") not in gone]
        return resp


class GroupMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:TEST_BOT_TOKEN"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = GroupWebDaemon()
        self.daemon.avatar_refreshed.extend([OWNER, ADMIN, ALICE, BOB, CAROL])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = ADMIN
        await self.b.wx.resolve_account()

        self.daemon.add_group(
            ROOM,
            "项目讨论群",
            ownerId=OWNER,
            administratorIds=[ADMIN],
            announcement="周五例会[微笑]",
            myDisplayName="小李",
        )
        self.daemon.group_members[ROOM] = [
            {"id": ALICE, "displayName": "小陈", "nickname": "Chen"},
            {"id": OWNER, "displayName": "王总", "nickname": "Wang"},
            {"id": ADMIN, "displayName": "小李", "roomDisplayName": "小李"},
        ]
        self.b.store.link(ROOM, -700, "👥 项目讨论群")

        self.daemon.add_group(
            WECOM_ROOM,
            "外部协作群",
            ownerId=OWNER,
            administratorIds=[],
        )
        self.daemon.group_members[WECOM_ROOM] = [
            {"id": OWNER, "displayName": "外部群主"},
            {"id": ADMIN, "displayName": "小李"},
        ]
        self.b.store.link(WECOM_ROOM, -701, "👥 外部协作群")

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(BOB, "小王", alias="bob_wx", remark="小王", relation="friend")
        self.daemon.add_contact(CAROL, "小周", alias="carol_wx", remark="小周", relation="friend")
        self.b.store.link(BOB, -702, "小王")

        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_group_commands_send_compact_mini_app_buttons(self):
        for cmd in ("/group", "/groupinfo"):
            await self.b.on_tg_message(tg_event(-700, 10, cmd))
            msg = self.b.bot.sent[-1]
            self.assertEqual(msg.text, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(len(msg.kwargs["buttons"]), 1)
            self.assertEqual(len(msg.kwargs["buttons"][0]), 1)
            btn = msg.kwargs["buttons"][0][0]
            self.assertEqual(btn.text, "群聊管理")
            self.assertEqual(_btn_url(btn), "https://t.me/mybot/app?startapp=g_r_42")

        # WeCom group encodes deterministically with i_ prefix
        await self.b.on_tg_message(tg_event(-701, 11, "/group"))
        wecom_btn = self.b.bot.sent[-1].kwargs["buttons"][0][0]
        self.assertEqual(_btn_url(wecom_btn), "https://t.me/mybot/app?startapp=g_i_88")

        # Direct chat still refused
        await self.b.on_tg_message(tg_event(-702, 12, "/group"))
        self.assertIn("这是单聊", self.b.bot.sent[-1].text)
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

    async def test_shell_auth_avatar_qr_and_signed_browser_mode(self):
        # 1) HTML shell via startapp=g_r_42
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=g_r_42") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("群聊管理", html_page)
            self.assertIn('"eid": "r_42"', html_page)
            self.assertIn("maximum-scale=1, user-scalable=no", html_page)
            self.assertIn("overflow-x: clip", html_page)
            self.assertIn("web_app_setup_back_button", html_page)
            self.assertIn("setupEdgeSwipeBack", html_page)
            self.assertIn("置顶聊天", html_page)
            self.assertIn("set_pin", html_page)
            self.assertNotIn("backdrop-filter", html_page)
            self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])

        # 2) Auth rejection
        async with self.http.post(f"{self.base}/group/r_42/data", json={}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"initData": _make_init_data(self.bot_token, 12345)},
        ) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/group/x_unknown/data",
            json={"initData": _make_init_data(self.bot_token, 999)},
        ) as r:
            self.assertEqual(r.status, 404)

        # 3) Authorized load: owner sorted first, admin second
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]
        g = data["group"]
        self.assertEqual(g["id"], ROOM)
        self.assertEqual(g["name"], "项目讨论群")
        self.assertEqual(g["memberCount"], 3)
        self.assertTrue(g["isManager"])
        self.assertTrue(g["canKick"])
        self.assertTrue(g["canEditAnnouncement"])
        self.assertEqual([m["id"] for m in data["members"]], [OWNER, ADMIN, ALICE])
        self.assertEqual(data["members"][0]["role"], "owner")
        self.assertEqual(data["members"][1]["role"], "admin")

        # 4) Scoped avatar & live QR proxy
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{data['members'][0]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/group/r_42/avatar/wxid_stranger?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{g['qrUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/png")
            self.assertEqual(await r.read(), self.daemon.qr_bytes)
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        async with self.http.get(f"{self.base}/group/r_42/qr?ticket=bad") as r:
            self.assertEqual(r.status, 403)

        # 5) Open member Contact Mini App link with &back=1
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "open_contact", "uid": ALICE},
        ) as r:
            self.assertEqual(r.status, 200)
            oc = await r.json()
        self.assertEqual(oc["pageUrl"], f"/wxcall/?tgWebAppStartParam=c_u_{ALICE}&back=1")

        # Cannot open self or non-member
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "open_contact", "uid": ADMIN},
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "open_contact", "uid": "wxid_stranger"},
        ) as r:
            self.assertEqual(r.status, 403)

        # 6) Plain browser signed mode when web_app_name is empty
        plain_wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed_url = plain_wa.group_link(ROOM)
        self.assertIn("https://example.com/wxcall/group/r_42?sig=", signed_url)
        sig = signed_url.split("sig=", 1)[1]
        self.b.web_app.app_name = ""
        async with self.http.post(f"{self.base}/group/r_42/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

    async def test_group_mutations_invite_kick_permissions_and_leave(self):
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            ticket = (await r.json())["ticket"]

        # 1) Rename, remark, my_name, mute, saved
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "rename", "name": "研发周会群"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["group"]["name"], "研发周会群")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_remark", "remark": "核心项目群"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["group"]["remark"], "核心项目群")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_my_name", "name": "李工"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["group"]["myDisplayName"], "李工")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_mute", "muted": True},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue((await r.json())["group"]["muted"])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            pin_res = await r.json()
        self.assertTrue(pin_res["group"]["pinned"])
        self.assertEqual(pin_res["message"], "已置顶该群聊")
        self.assertTrue(self.daemon.threads[ROOM]["pinned"])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_pin", "pinned": False},
        ) as r:
            self.assertEqual(r.status, 200)
            unpin_res = await r.json()
        self.assertFalse(unpin_res["group"]["pinned"])
        self.assertEqual(unpin_res["message"], "已取消置顶")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_saved", "saved": True},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue((await r.json())["group"]["savedToContacts"])

        # 2) Announcement publish & clear
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_announcement", "text": "明早十点评审"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["group"]["announcement"], "明早十点评审")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "clear_announcement"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["group"]["announcement"], "")

        # 3) Invite candidates & invite member
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "invite_candidates", "query": "小"},
        ) as r:
            self.assertEqual(r.status, 200)
            cands = (await r.json())["candidates"]
        cand_ids = [c["id"] for c in cands]
        self.assertIn(BOB, cand_ids)
        self.assertIn(CAROL, cand_ids)
        self.assertNotIn(ALICE, cand_ids)

        # Candidate avatar became authorized
        bob_cand = next(c for c in cands if c["id"] == BOB)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{bob_cand['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "invite", "members": [BOB]},
        ) as r:
            self.assertEqual(r.status, 200)
            inv_res = await r.json()
        self.assertIn(BOB, [m["id"] for m in inv_res["members"]])

        # 4) Kick member
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "kick", "members": [BOB]},
        ) as r:
            self.assertEqual(r.status, 200)
            kick_res = await r.json()
        self.assertNotIn(BOB, [m["id"] for m in kick_res["members"]])

        # 5) Live refresh calls both group & members refresh
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "get", "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
        self.assertIn(f"groups/{ROOM}/refresh", self.daemon.refreshed)
        self.assertIn(f"groups/{ROOM}/members/refresh", self.daemon.refreshed)

        # 6) Non-manager WeCom group checks: remark refused (400), announcement/kick refused (403)
        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"initData": owner_init},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_data = await r.json()
        wc_ticket = wc_data["ticket"]
        self.assertTrue(wc_data["group"]["isWecom"])
        self.assertFalse(wc_data["group"]["isManager"])
        self.assertFalse(wc_data["group"]["canEditRemark"])
        self.assertFalse(wc_data["group"]["canKick"])

        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"ticket": wc_ticket, "action": "set_remark", "remark": "x"},
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"ticket": wc_ticket, "action": "set_announcement", "text": "hi"},
        ) as r:
            self.assertEqual(r.status, 403)

        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"ticket": wc_ticket, "action": "kick", "members": [OWNER]},
        ) as r:
            self.assertEqual(r.status, 403)

        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"ticket": wc_ticket, "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue((await r.json())["group"]["pinned"])

        # 7) Leave group
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "leave"},
        ) as r:
            self.assertEqual(r.status, 200)
            lv = await r.json()
        self.assertFalse(lv["group"]["isInGroup"])
        self.assertIsNone(lv["group"]["pinned"])
        self.assertFalse(lv["group"]["canLeave"])

    async def test_group_cache_prewarm_and_back_button_receivers(self):
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=g_r_42&back=1") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("TelegramGameProxy.receiveEvent", html_page)
            self.assertIn("TelegramGameProxy_receiveEvent", html_page)
            self.assertIn("syncTgChrome(false, backToPrev, true)", html_page)
            self.assertIn("wxGroupCache:", html_page)

        # First load populates RAM cache; second load hits cache without extra daemon calls
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            first = await r.json()
        self.assertIn(ROOM, self.b.web_app._group_cache)

        self.daemon.http_calls.clear()
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": first["ticket"], "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            second = await r.json()
        self.assertEqual(second["group"]["name"], "项目讨论群")
        self.assertEqual(self.daemon.http_calls, [])

        # group.updated SSE event invalidates cached group state
        self.daemon.groups[ROOM]["name"] = "更新后的群名"
        self.daemon.groups[ROOM]["displayName"] = "更新后的群名"
        await self.b.handle_event({"kind": "group.updated", "data": {"groupId": ROOM}})
        self.assertNotIn(ROOM, self.b.web_app._group_cache)
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": second["ticket"], "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            refreshed = await r.json()
        self.assertEqual(refreshed["group"]["name"], "更新后的群名")

    async def test_group_remembers_member_rooms_without_polluting_invite_candidates(self):
        owner_init = _make_init_data(self.bot_token, 999)
        wecom_member = "7881300099@openim"
        self.daemon.group_members[ROOM].append(
            {"id": wecom_member, "displayName": "群内企微", "nickname": "群内企微"},
        )

        # Loading group state remembers real members' rooms
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]
        self.assertIn(ROOM, self.b.web_app._member_rooms.get(ALICE, ()))
        self.assertIn(ROOM, self.b.web_app._member_rooms.get(wecom_member, ()))
        self.assertIn(ROOM, self.b.web_app._openim_rooms.get(wecom_member, ()))

        # invite_candidates (BOB, CAROL are NOT in ROOM) must NOT pollute _member_rooms
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "invite_candidates", "query": ""},
        ) as r:
            self.assertEqual(r.status, 200)
            ic = await r.json()
        self.assertTrue(any(c["id"] == BOB for c in ic["candidates"]))
        self.assertNotIn(ROOM, self.b.web_app._member_rooms.get(BOB, ()))
        self.assertNotIn(ROOM, self.b.web_app._member_rooms.get(CAROL, ()))

        # open_contact promotes ROOM to front while preserving exact pageUrl shape
        self.b.web_app._remember_member_room(ALICE, "99@chatroom")
        self.assertEqual(self.b.web_app._member_rooms[ALICE][0], "99@chatroom")
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "open_contact", "uid": ALICE},
        ) as r:
            self.assertEqual(r.status, 200)
            oc = await r.json()
        self.assertEqual(oc["pageUrl"], f"/wxcall/?tgWebAppStartParam=c_u_{ALICE}&back=1")
        self.assertEqual(self.b.web_app._member_rooms[ALICE][0], ROOM)

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "open_contact", "uid": wecom_member},
        ) as r:
            self.assertEqual(r.status, 200)
            oc_wc = await r.json()
        self.assertIn("tgWebAppStartParam=c_x_", oc_wc["pageUrl"])
        self.assertIn("&back=1", oc_wc["pageUrl"])
        self.assertEqual(self.b.web_app._member_rooms[wecom_member][0], ROOM)
        self.assertEqual(self.b.web_app._openim_rooms[wecom_member][0], ROOM)

        # Blocked friends are excluded from invite_candidates
        blocked_cand = "wxid_blocked_cand"
        self.daemon.add_contact(blocked_cand, "黑名单候选", relation="friend", blocked=True)
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "invite_candidates", "query": "黑名单"},
        ) as r:
            self.assertEqual(r.status, 200)
            ic_blk = await r.json()
        self.assertEqual(ic_blk["candidates"], [])

    async def test_v43_group_mini_app_fold(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Ordinary groups can fold; WeCom groups cannot fold
        self.daemon.threads[ROOM]["folded"] = False
        self.daemon.threads[WECOM_ROOM]["folded"] = False
        self.b.web_app.invalidate_group(ROOM)
        self.b.web_app.invalidate_group(WECOM_ROOM)

        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            v43 = await r.json()
        ticket = v43["ticket"]
        self.assertTrue(v43["group"]["canFold"])
        self.assertFalse(v43["group"]["folded"])

        async with self.http.post(f"{self.base}/group/i_88/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            wc = await r.json()
        self.assertFalse(wc["group"]["canFold"])
        self.assertIsNone(wc["group"]["folded"])

        async with self.http.post(
            f"{self.base}/group/i_88/data",
            json={"ticket": wc["ticket"], "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("只支持普通微信群", (await r.json())["error"])

        # 3) Folding unmuted group returns 409/400 friendly fold_requires_mute message
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 409)
            self.assertIn("消息免打扰", (await r.json())["error"])

        # 4) Mute + pin, then fold -> auto-unpins & invalidates directory cache
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_mute", "muted": True},
        ) as r:
            self.assertEqual(r.status, 200)
            m_res = await r.json()
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": m_res["ticket"], "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            p_res = await r.json()
        self.assertTrue(p_res["group"]["pinned"])
        self.b.web_app._directory_cache = ({"dummy": True}, time.monotonic())

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": p_res["ticket"], "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 200)
            f_res = await r.json()
        self.assertTrue(f_res["ok"])
        self.assertTrue(f_res["group"]["folded"])
        self.assertFalse(f_res["group"]["pinned"])
        self.assertIn("已自动取消置顶", f_res["message"])
        self.assertIsNone(self.b.web_app._directory_cache)

        # 5) Turning off mute on folded ordinary group auto-unfolds it
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": f_res["ticket"], "action": "set_mute", "muted": False},
        ) as r:
            self.assertEqual(r.status, 200)
            um_res = await r.json()
        self.assertFalse(um_res["group"]["muted"])
        self.assertFalse(um_res["group"]["folded"])
        self.assertIn("已自动取消折叠", um_res["message"])

        # 6) group.html includes fold UI & keeps CSP/performance invariants
        html_src = load_text("group.html")
        for needle in ("折叠该群聊", "set_fold", "canFold", "clearDirCaches", "section-ft"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)

    async def test_group_miniapp_entry_cards_auto_cleanup_after_60s(self):
        self.assertEqual(self.b._panel_notice_ttl, 60.0)
        self.b._panel_notice_ttl = 0.01
        for i, cmd_text in enumerate(
            ("/group", "/info", "/groupname", "/myname", "/announce", "/groupqr", "/invite", "/kick", "/remark"),
            start=801,
        ):
            await self.b.on_tg_message(tg_event(-700, i, cmd_text))
            card = self.b.bot.sent[-1]
            self.assertIn(i, self.b.user.deleted, f"cmd should be deleted for {cmd_text}")
            self.assertTrue(card.kwargs.get("silent"), f"entry card should be silent for {cmd_text}")
            await asyncio.wait_for(asyncio.gather(*list(self.b._notice_tasks)), timeout=2.0)
            self.assertIn(card.id, self.b.bot.deleted, f"entry card should auto-delete for {cmd_text}")

    async def test_group_stable_ticket_avatar_etag_304_and_openim_discover_outside_avatar_slots(self):
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r1:
            self.assertEqual(r1.status, 200)
            d1 = await r1.json()
        async with self.http.post(f"{self.base}/group/r_42/data", json={"ticket": d1["ticket"]}) as r2:
            self.assertEqual(r2.status, 200)
            d2 = await r2.json()
        self.assertEqual(d1["ticket"], d2["ticket"])
        self.assertEqual(d1["members"][0]["avatarUrl"], d2["members"][0]["avatarUrl"])

        av_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{d1['members'][0]['avatarUrl']}"
        async with self.http.get(av_url) as r_av1:
            self.assertEqual(r_av1.status, 200)
            etag = r_av1.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        async with self.http.get(av_url, headers={"If-None-Match": etag}) as r_av2:
            self.assertEqual(r_av2.status, 304)
            self.assertEqual(r_av2.headers.get("ETag"), etag)

        # OpenIM room discovery runs outside _avatar_slots and negatively caches misses
        app = self.b.web_app
        acquired = []
        for _ in range(8):
            await app._avatar_slots.acquire()
            acquired.append(True)
        try:
            missing_uid = "99999999@openim"
            rooms1 = await asyncio.wait_for(app._discover_openim_rooms(missing_uid), timeout=2.0)
            self.assertEqual(rooms1, [])
            self.assertIn(missing_uid, app._openim_rooms_missing)
            # Second call hits negative cache immediately without probing daemon
            rooms2 = await asyncio.wait_for(app._discover_openim_rooms(missing_uid), timeout=1.0)
            self.assertEqual(rooms2, [])
        finally:
            for _ in acquired:
                app._avatar_slots.release()

    async def test_group_admins_join_approval_and_pins(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) As non-owner admin (self=ADMIN, owner=OWNER), cannot manage admins or join approval, CAN manage pins
        async with self.http.post(f"{self.base}/group/r_42/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            d_adm = await r.json()
        ticket = d_adm["ticket"]
        self.assertFalse(d_adm["group"]["isOwner"])
        self.assertFalse(d_adm["group"]["canManageAdmins"])
        self.assertFalse(d_adm["group"]["canManageJoinApproval"])
        self.assertTrue(d_adm["group"]["canViewPins"])
        self.assertTrue(d_adm["group"]["canManagePins"])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_admin", "memberId": ALICE, "isAdmin": True},
        ) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_join_approval", "required": True},
        ) as r:
            self.assertEqual(r.status, 403)

        # 2) As owner: can add/remove admins and toggle join approval
        self.daemon.groups[ROOM]["ownerId"] = ADMIN
        self.daemon.groups[ROOM]["administratorIds"] = []
        self.b.web_app.invalidate_group(ROOM)
        async with self.http.post(f"{self.base}/group/r_42/data", json={"ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            d_own = await r.json()
        self.assertTrue(d_own["group"]["isOwner"])
        self.assertTrue(d_own["group"]["canManageAdmins"])
        self.assertTrue(d_own["group"]["canManageJoinApproval"])
        self.assertFalse(d_own["group"]["joinApproval"])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_admin", "memberId": ALICE, "isAdmin": True},
        ) as r:
            self.assertEqual(r.status, 200)
            add_res = await r.json()
        self.assertTrue(add_res["ok"])
        self.assertEqual(add_res["group"]["adminCount"], 1)
        self.assertIn(ALICE, self.daemon.groups[ROOM]["administratorIds"])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_admin", "memberId": ALICE, "isAdmin": False},
        ) as r:
            self.assertEqual(r.status, 200)
            rm_res = await r.json()
        self.assertEqual(rm_res["group"]["adminCount"], 0)
        self.assertEqual(self.daemon.groups[ROOM]["administratorIds"], [])

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "set_join_approval", "required": True},
        ) as r:
            self.assertEqual(r.status, 200)
            ja_res = await r.json()
        self.assertTrue(ja_res["group"]["joinApproval"])
        self.assertIn("已开启群聊邀请确认", ja_res["message"])

        # 3) Group pins list & unpin + /pins command Mini App button
        self.daemon.group_pins[ROOM] = [
            {
                "id": 7,
                "messageId": "m7",
                "messageType": 1,
                "pinnedById": ADMIN,
                "senderId": ALICE,
                "serverId": "7001",
                "summary": "重要通知[微笑]",
            }
        ]
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "list_pins"},
        ) as r:
            self.assertEqual(r.status, 200)
            lp = await r.json()
        self.assertEqual(len(lp["items"]), 1)
        self.assertEqual(lp["items"][0]["id"], 7)
        self.assertEqual(lp["items"][0]["senderName"], "小陈")
        self.assertEqual(lp["items"][0]["pinnedByName"], "我")

        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "unpin_message", "pinId": 7},
        ) as r:
            self.assertEqual(r.status, 200)
            up = await r.json()
        self.assertTrue(up["ok"])
        self.assertEqual(up["items"], [])

        # Old daemon (< 4.15.0) list_pins degrades gracefully with unsupported=True
        self.daemon.pin_error = (404, "route_not_found")
        async with self.http.post(
            f"{self.base}/group/r_42/data",
            json={"ticket": ticket, "action": "list_pins"},
        ) as r:
            self.assertEqual(r.status, 200)
            uns = await r.json()
        self.assertTrue(uns.get("unsupported"))
        self.assertEqual(uns["items"], [])
        self.daemon.pin_error = None

        # /pins in WebApp mode opens Mini App pins tab
        await self.b.on_tg_message(tg_event(-700, 912, "/pins"))
        pins_btn = self.b.bot.sent[-1].kwargs["buttons"][0][0]
        self.assertEqual(pins_btn.text, "群置顶消息")
        pins_eid = _btn_url(pins_btn).split("?startapp=g_", 1)[1]
        self.assertEqual(self.b.web_app._resolve_group_entry(pins_eid), (ROOM, "pins"))

        # WeCom group hides admins, join approval & pins
        async with self.http.post(f"{self.base}/group/i_88/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            wc_g = (await r.json())["group"]
        self.assertFalse(wc_g["canManageAdmins"])
        self.assertFalse(wc_g["canManageJoinApproval"])
        self.assertFalse(wc_g["canViewPins"])

        # group.html includes new views & keeps CSP invariants
        html_src = load_text("group.html")
        for needle in ("群管理员", "群聊邀请确认", "群置顶消息", "set_admin", "set_join_approval", "list_pins", "unpin_message"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
