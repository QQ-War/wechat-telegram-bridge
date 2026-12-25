"""WeChat Address Book (通讯录) Mini App tests."""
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
from telethon import types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import GROUP_HELP, HELP, PRIVATE_BOT_COMMANDS, TOPIC_GROUP_HELP, TOPIC_HELP, format_help
from bridge.moments import _MOMENTS_OPEN_PROMPT
from bridge.webapp import WebApp
from bridge.webapp.directory import char_pinyin_initial, pinyin_initial, pinyin_initials, pinyin_sort_key
from tests.fakes import AVATAR, FakeBot, FakeUser, tg_event
from tests.test_groups import GroupDaemon

SELF_ID = "wxid_demo_self"
FRIEND_A = "wxid_anna"
FRIEND_L = "wxid_linmei"
FRIEND_Z = "wxid_zeng"
FRIEND_C = "wxid_chu"
FRIEND_NUM = "wxid_num"
WECOM_USER = "25984000001@openim"
OA_ID = "gh_demo_news"
ROOM_SAVED = "101@chatroom"
ROOM_OTHER = "202@im.chatroom"
NEW_ROOM = "303@chatroom"


def _btn_url(btn) -> str | None:
    return getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", None)


def _make_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else int(auth_date)),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class DirectoryDaemon(GroupDaemon):
    def __init__(self):
        super().__init__()
        self.labels: list[dict] = [
            {"id": 1, "name": "同事", "sortOrder": 1},
            {"id": 2, "name": "朋友", "sortOrder": 2},
        ]
        self.next_label_id = 10
        self.created_groups: list[dict] = []
        self.http_calls: list[tuple[str, str]] = []
        self.minimal_group_list = False
        self.group_detail_errors: dict[str, tuple[int, str]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.http_calls.append((request.method, request.url.path))
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        m = request.method

        if rest == ["operations", "ctop"] and m == "GET":
            return httpx.Response(200, json=self.contact_op)

        # Contact labels CRUD
        if rest == ["contact-labels"] and m == "GET":
            return httpx.Response(200, json={"items": list(self.labels), "refreshPending": False})
        if rest == ["contact-labels", "refresh"] and m == "POST":
            return httpx.Response(200, json={"id": "lbref", "state": "succeeded"})
        if rest == ["contact-labels"] and m == "POST":
            body = json.loads(request.content)
            name = body["name"]
            for lb in self.labels:
                if lb["name"] == name:
                    return httpx.Response(200, json={"id": "lbnew", "state": "succeeded", "result": {"id": lb["id"], "name": name, "reused": True}})
            lid = self.next_label_id
            self.next_label_id += 1
            self.labels.append({"id": lid, "name": name, "sortOrder": lid})
            return httpx.Response(200, json={"id": "lbnew", "state": "succeeded", "result": {"id": lid, "name": name}})
        if len(rest) == 2 and rest[0] == "contact-labels" and m == "PATCH":
            lid = int(rest[1])
            body = json.loads(request.content)
            for lb in self.labels:
                if lb["id"] == lid:
                    lb["name"] = body["name"]
                    for c in self.contacts.values():
                        for clb in c.get("labels") or []:
                            if clb.get("id") == lid:
                                clb["name"] = body["name"]
                    return httpx.Response(200, json={"id": "lbren", "state": "succeeded"})
            return httpx.Response(404, json={"error": {"code": "contact_label_not_found"}})
        if len(rest) == 2 and rest[0] == "contact-labels" and m == "DELETE":
            lid = int(rest[1])
            self.labels = [lb for lb in self.labels if lb["id"] != lid]
            for c in self.contacts.values():
                if isinstance(c.get("labels"), list):
                    c["labels"] = [clb for clb in c["labels"] if clb.get("id") != lid]
            return httpx.Response(200, json={"id": "lbdel", "state": "succeeded"})

        # Contact label update via PATCH /contacts/{id}
        if len(rest) == 2 and rest[0] == "contacts" and m == "PATCH":
            body = json.loads(request.content)
            if "labelIds" in body:
                cur = self.contacts.get(rest[1]) or {}
                if body.get("expectedVersion") != cur.get("privacyVersion"):
                    return httpx.Response(412, json={"error": {"code": "stale_contact_privacy"}})
                by_id = {lb["id"]: lb["name"] for lb in self.labels}
                cur["labels"] = [{"id": int(i), "name": by_id.get(int(i), f"#{i}")} for i in body["labelIds"]]
                cur["privacyVersion"] = str(cur.get("privacyVersion") or "") + "x"
                return httpx.Response(200, json={"id": "ctlb", "state": "succeeded"})

        # List groups (optional minimal catalog shape matching real agent-wechat GET /groups)
        if rest == ["groups"] and m == "GET":
            q = (request.url.params.get("search") or "").lower()
            items = []
            for g in self.groups.values():
                if q and q not in (g.get("displayName") or "").lower() and q not in g["id"].lower():
                    continue
                if self.minimal_group_list:
                    row = {
                        "id": g["id"],
                        "roomId": g["id"],
                        "displayName": g.get("displayName"),
                        "ownerId": g.get("ownerId"),
                        "announcement": g.get("announcement"),
                    }
                    if not getattr(self, "omit_group_version", False):
                        row["version"] = str(g.get("version") or "1")
                    items.append(row)
                else:
                    items.append(g)
            return httpx.Response(200, json={"items": items, "nextCursor": None})

        if len(rest) == 2 and rest[0] == "groups" and m == "GET" and rest[1] in self.group_detail_errors:
            st, code = self.group_detail_errors[rest[1]]
            return httpx.Response(st, json={"error": {"code": code}})

        # Create group via POST /groups
        if rest == ["groups"] and m == "POST":
            body = json.loads(request.content)
            self.created_groups.append(body)
            gname = body.get("name") or "新群聊"
            self.add_group(NEW_ROOM, gname, memberCount=len(body.get("members") or []) + 1, savedToContacts=False)
            return httpx.Response(200, json={
                "id": "gcreate",
                "state": "succeeded",
                "result": {"roomId": NEW_ROOM, "remoteOutcome": "accepted"},
            })

        return super().handler(request)


class PinyinHelperTests(unittest.TestCase):
    def test_pinyin_initials_and_sorting(self):
        self.assertEqual(char_pinyin_initial("a"), "A")
        self.assertEqual(char_pinyin_initial("安"), "A")
        self.assertEqual(char_pinyin_initial("林"), "L")
        self.assertEqual(char_pinyin_initial("曾"), "Z")  # polyphonic surname
        self.assertEqual(char_pinyin_initial("褚"), "C")  # GB2312 Level-2 surname
        self.assertEqual(char_pinyin_initial("梓"), "Z")  # Level-2 given name char
        self.assertEqual(char_pinyin_initial("1"), "#")
        self.assertEqual(pinyin_initial("林梅"), "L")
        self.assertEqual(pinyin_initial("123测试"), "#")
        self.assertEqual(pinyin_initial("林梅", py_hint="Custom"), "C")
        self.assertIn("lm", pinyin_initials("林梅"))

        names = ["123客服", "周宁", "安娜", "Bob", "林梅", "曾工"]
        ordered = sorted(names, key=pinyin_sort_key)
        self.assertEqual(ordered[-1], "123客服")
        self.assertLess(ordered.index("安娜"), ordered.index("Bob"))
        self.assertLess(ordered.index("Bob"), ordered.index("林梅"))
        self.assertLess(ordered.index("林梅"), ordered.index("曾工"))


class DirectoryMiniAppTests(unittest.IsolatedAsyncioTestCase):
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
        self.daemon = DirectoryDaemon()
        self.daemon.avatar_refreshed.extend([FRIEND_A, FRIEND_L, FRIEND_Z, WECOM_USER, OA_ID, ROOM_SAVED])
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
        self.b._self_wxid = SELF_ID
        await self.b.wx.resolve_account()

        # Populate synthetic directory fixtures
        self.daemon.add_contact(
            FRIEND_A, "安娜", alias="anna_demo", nickname="Anna", remark="安娜", relation="friend",
            privacy={"chatsOnly": True, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1", labels=[{"id": 2, "name": "朋友"}],
        )
        self.daemon.add_contact(
            FRIEND_L, "林梅", alias="linmei_demo", nickname="Lin", remark="林梅", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1", labels=[{"id": 1, "name": "同事"}],
        )
        self.daemon.add_contact(
            FRIEND_Z, "曾工", alias="zeng_demo", nickname="Zeng", remark="曾工", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1", labels=[],
        )
        self.daemon.add_contact(
            FRIEND_C, "褚涛", alias="chu_demo", relation="friend", privacyVersion="v1", labels=[],
        )
        self.daemon.add_contact(
            FRIEND_NUM, "123演示", relation="friend", privacyVersion="v1", labels=[],
        )
        self.daemon.add_contact(
            WECOM_USER, "陈经理", relation="friend",
            classification={"category": "openim", "openIm": {"wordings": [{"languageId": 1, "text": "星辰科技"}]}},
        )
        self.daemon.add_contact(
            OA_ID, "科技早报", alias="tech_daily", relation="unknown",
            classification={"category": "business"},
        )
        self.daemon.add_group(ROOM_SAVED, "核心研发群", savedToContacts=True, memberCount=12)
        self.daemon.add_group(ROOM_OTHER, "外部联调群", savedToContacts=False, memberCount=5)
        self.daemon.add_request("req1", "wxid_newbie", "小周", message="你好，交流项目", direction="incoming")
        self.daemon.add_request("req2", "wxid_wait", "吴磊", message="我是小李", direction="outgoing", actionable=False)

        self.b.store.link(FRIEND_L, -901, "林梅")
        self.b.store.link(ROOM_SAVED, -902, "👥 核心研发群")

        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _run_private_cmd(self, text: str):
        box = []

        async def reply(msg, **kw):
            box.append((msg, kw))
            return SimpleNamespace(text=msg, kwargs=kw)

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_private_contacts_command_and_menu_filtering(self):
        self.assertIn("contacts", [c for c, _ in PRIVATE_BOT_COMMANDS])
        self.assertIn("<code>/contacts</code>", format_help(HELP, web_app=True))
        self.assertNotIn("<code>/contacts</code>", format_help(HELP, web_app=False))

        for cmd, expected_tab in (("/contacts", "d_main"), ("/txl", "d_main"), ("/contacts 群聊", "d_groups")):
            text, kw = await self._run_private_cmd(cmd)
            self.assertEqual(text, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(len(kw["buttons"]), 1)
            self.assertEqual(len(kw["buttons"][0]), 1)
            btn = kw["buttons"][0][0]
            self.assertEqual(btn.text, "通讯录")
            self.assertEqual(_btn_url(btn), f"https://t.me/mybot/app?startapp={expected_tab}")

        # Fallback text when web_app is None
        saved_wa = self.b.web_app
        self.b.web_app = None
        try:
            text, kw = await self._run_private_cmd("/contacts")
            self.assertIn("WEB_APP_URL", text)
            self.assertIsNone(kw.get("buttons"))
        finally:
            self.b.web_app = saved_wa

    async def test_shell_auth_directory_state_and_cross_page_links(self):
        # 1) HTML shell via ?tgWebAppStartParam=d_main
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=d_main") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("通讯录", html_page)
            self.assertIn('"eid": "main"', html_page)
            self.assertIn("maximum-scale=1, user-scalable=no", html_page)
            self.assertIn("overflow-x: clip", html_page)
            self.assertIn("web_app_setup_back_button", html_page)
            self.assertIn("setupEdgeSwipeBack", html_page)
            self.assertIn("az-rail", html_page)
            self.assertNotIn("backdrop-filter", html_page)
            self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])

        # Group HTML now supports ?back=1
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=g_r_101&back=1") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("backToPrev", await r.text())

        # 2) Auth rejections
        async with self.http.post(f"{self.base}/directory/main/data", json={}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": _make_init_data(self.bot_token, 12345)},
        ) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/directory/bogus/data",
            json={"initData": _make_init_data(self.bot_token, 999)},
        ) as r:
            self.assertEqual(r.status, 404)

        # 3) Authorized load: verify classification, A-Z sorting, counts
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]

        self.assertEqual(data["counts"]["friends"], 5)
        self.assertEqual(data["counts"]["pendingRequests"], 1)
        self.assertEqual(data["counts"]["chatsOnly"], 1)
        self.assertEqual(data["counts"]["groups"], 2)
        self.assertEqual(data["counts"]["savedGroups"], 1)
        self.assertEqual(data["counts"]["labels"], 2)
        self.assertEqual(data["counts"]["oa"], 1)
        self.assertEqual(data["counts"]["wecom"], 1)

        # Friend ordering: A -> C -> L -> Z -> #
        self.assertEqual(
            [(f["id"], f["letter"]) for f in data["friends"]],
            [(FRIEND_A, "A"), (FRIEND_C, "C"), (FRIEND_L, "L"), (FRIEND_Z, "Z"), (FRIEND_NUM, "#")],
        )
        # WeCom company extracted from openIm wordings
        self.assertEqual(data["wecom"][0]["id"], WECOM_USER)
        self.assertEqual(data["wecom"][0]["company"], "星辰科技")
        # Saved group sorted first
        self.assertEqual([g["id"] for g in data["groups"]], [ROOM_SAVED, ROOM_OTHER])

        # 4) Scoped avatar proxy
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{data['friends'][0]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/directory/main/avatar/wxid_unauthorized?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 5) Cross-page contact/group links with &back=1
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "open_contact", "uid": FRIEND_L},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["pageUrl"], f"/wxcall/?tgWebAppStartParam=c_u_{FRIEND_L}&back=1")
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "open_group", "room": ROOM_SAVED},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["pageUrl"], "/wxcall/?tgWebAppStartParam=g_r_101&back=1")

        # 6) Plain browser signed URL mode
        plain_wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed = plain_wa.directory_link(tab="groups")
        self.assertIn("https://example.com/wxcall/directory/groups?sig=", signed)
        sig = signed.split("sig=", 1)[1]
        self.b.web_app.app_name = ""
        async with self.http.post(f"{self.base}/directory/groups/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

    async def test_requests_discover_labels_create_group_sync_and_open_chat(self):
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            ticket = (await r.json())["ticket"]

        # 1) Requests list & accept (chats-only) + delete
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "requests"},
        ) as r:
            self.assertEqual(r.status, 200)
            rq = await r.json()
        self.assertEqual(rq["pendingRequests"], 1)
        self.assertEqual(rq["requests"][0]["id"], "req1")
        self.assertTrue(rq["requests"][0]["actionable"])

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "accept_request", "requestId": "req1", "chatsOnly": True},
        ) as r:
            self.assertEqual(r.status, 200)
            acc = await r.json()
        self.assertEqual(acc["pendingRequests"], 0)
        self.assertIn("仅聊天", acc["message"])

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "delete_request", "requestId": "req2"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertNotIn("req2", [x["id"] for x in (await r.json())["requests"]])

        # 2) Discover & send friend request
        self.daemon.discovery = {"recipientRef": "ref_token_123", "displayName": "孙敏"}
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "discover", "query": "sunmin_wx"},
        ) as r:
            self.assertEqual(r.status, 200)
            disc = (await r.json())["result"]
        self.assertEqual(disc["recipientRef"], "ref_token_123")

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={
                "ticket": ticket,
                "action": "send_request",
                "recipientRef": "ref_token_123",
                "greeting": "你好，请多关照",
                "chatsOnly": False,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("已发送", (await r.json())["message"])

        # 3) Labels CRUD + batch member edit
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "label_create", "name": "设计组"},
        ) as r:
            self.assertEqual(r.status, 200)
            cr = await r.json()
        new_lid = cr["createdLabelId"]
        self.assertIsNotNone(new_lid)

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "label_rename", "id": new_lid, "name": "产品设计"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("产品设计", [lb["name"] for lb in (await r.json())["labels"]])

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={
                "ticket": ticket,
                "action": "label_set_members",
                "labelId": new_lid,
                "addIds": [FRIEND_L, FRIEND_Z],
                "removeIds": [],
            },
        ) as r:
            self.assertEqual(r.status, 200)
            sm = await r.json()
        lb_obj = next(lb for lb in sm["labels"] if lb["id"] == new_lid)
        self.assertEqual(lb_obj["count"], 2)

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "label_delete", "id": new_lid},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertNotIn(new_lid, [lb["id"] for lb in (await r.json())["labels"]])

        # 4) Create group (requires >= 2 members)
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "create_group", "members": [FRIEND_L]},
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "create_group", "members": [FRIEND_L, FRIEND_Z], "name": "项目协作群"},
        ) as r:
            self.assertEqual(r.status, 200)
            cg = await r.json()
        self.assertEqual(cg["groupId"], NEW_ROOM)
        self.assertEqual(cg["groupPageUrl"], "/wxcall/?tgWebAppStartParam=g_r_303&back=1")
        self.assertEqual(self.daemon.created_groups[-1]["name"], "项目协作群")

        # 5) Sync contacts
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "sync_contacts"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue((await r.json())["complete"])
        self.assertEqual(self.daemon.contact_syncs, 1)

        # 6) Open chat (existing bridged chat)
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "open_chat", "wxId": ROOM_SAVED, "name": "核心研发群"},
        ) as r:
            self.assertEqual(r.status, 200)
            oc = await r.json()
        self.assertTrue(oc["existed"])

    async def test_webapp_streamlined_menus_smart_info_and_scheme_a_shortcuts(self):
        # 1) Streamlined bot command menus when WEB_APP_URL is configured
        await self.b.sync_bot_commands()
        scopes = {s: [c for c, _ in cmds] for s, cmds in self.b.bot.commands}
        priv = scopes[types.BotCommandScopeUsers]
        grp = scopes[types.BotCommandScopeChats]
        self.assertEqual(
            priv,
            ["contacts", "moments", "me", "fav", "open", "transfers", "chats", "link", "status", "wxlogin", "voip", "help"],
        )
        self.assertEqual(
            grp,
            [
                "info", "moments", "members", "call", "recall", "pinmsg", "pat", "card", "jielong",
                "transfers", "wx", "rename", "avatar", "link", "unlink", "oaforum", "help",
            ],
        )
        for hidden_priv in ("find", "requests", "labels", "add", "newgroup", "syncnames"):
            self.assertNotIn(hidden_priv, priv)
        for hidden_grp in (
            "contact", "group", "remark", "labels", "announce", "groupqr",
            "invite", "kick", "groupname", "myname", "mute", "unmute", "pin", "unpin", "leave",
        ):
            self.assertNotIn(hidden_grp, grp)

        # Non-WEB_APP_URL menus include pin/unpin; WEB_APP_URL topic menu also hides them
        from bridge.formatting import GROUP_BOT_COMMANDS, TOPIC_GROUP_BOT_COMMANDS, WEBAPP_TOPIC_GROUP_BOT_COMMANDS
        for cmd in ("pin", "unpin"):
            self.assertIn(cmd, [c for c, _ in GROUP_BOT_COMMANDS])
            self.assertIn(cmd, [c for c, _ in TOPIC_GROUP_BOT_COMMANDS])
            self.assertNotIn(cmd, [c for c, _ in WEBAPP_TOPIC_GROUP_BOT_COMMANDS])

        # Help texts are streamlined when web_app=True, and legacy full CLI when web_app=False
        self.assertIn("<code>/info</code>", format_help(GROUP_HELP, web_app=True))
        self.assertNotIn("<code>/groupqr</code>", format_help(GROUP_HELP, web_app=True))
        self.assertNotIn("<code>/pin</code>", format_help(GROUP_HELP, web_app=True))
        self.assertNotIn("<code>/unpin</code>", format_help(GROUP_HELP, web_app=True))
        self.assertIn("<code>/groupqr</code>", format_help(GROUP_HELP, web_app=False))
        self.assertIn("<code>/pin</code>", format_help(GROUP_HELP, web_app=False))
        self.assertIn("<code>/unpin</code>", format_help(GROUP_HELP, web_app=False))
        self.assertIn("<code>/contacts</code>", format_help(TOPIC_HELP, web_app=True))
        self.assertNotIn("<code>/requests</code>", format_help(TOPIC_HELP, web_app=True))
        self.assertNotIn("<code>/pin</code>", format_help(TOPIC_HELP, web_app=True))
        self.assertIn("<code>/requests</code>", format_help(TOPIC_HELP, web_app=False))
        self.assertIn("<code>/pin</code>", format_help(TOPIC_HELP, web_app=False))
        self.assertIn("<code>/info</code>", format_help(TOPIC_GROUP_HELP, web_app=True))
        self.assertNotIn("<code>/pin</code>", format_help(TOPIC_GROUP_HELP, web_app=True))
        self.assertIn("<code>/pin</code>", format_help(TOPIC_GROUP_HELP, web_app=False))

        # 2) Smart /info dispatches to Contact Profile in direct chat and Group Info in group chat
        await self.b.on_tg_message(tg_event(-901, 20, "/info"))
        direct_info = self.b.bot.sent[-1]
        self.assertEqual(direct_info.text, _MOMENTS_OPEN_PROMPT)
        self.assertEqual(direct_info.kwargs["buttons"][0][0].text, "好友资料")
        self.assertEqual(_btn_url(direct_info.kwargs["buttons"][0][0]), f"https://t.me/mybot/app?startapp=c_u_{FRIEND_L}")

        await self.b.on_tg_message(tg_event(-902, 21, "/info"))
        group_info = self.b.bot.sent[-1]
        self.assertEqual(group_info.text, _MOMENTS_OPEN_PROMPT)
        self.assertEqual(group_info.kwargs["buttons"][0][0].text, "群聊管理")
        self.assertEqual(_btn_url(group_info.kwargs["buttons"][0][0]), "https://t.me/mybot/app?startapp=g_r_101")

        # 3) Scheme A private bare shortcuts jump directly to corresponding Mini App tabs
        for cmd, btn_label, expected_param in (
            ("/requests", "新的朋友", "d_requests"),
            ("/labels", "联系人标签", "d_labels"),
            ("/add", "添加朋友", "d_add"),
            ("/newgroup", "发起群聊", "d_new_group"),
        ):
            txt, kw = await self._run_private_cmd(cmd)
            self.assertEqual(txt, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(kw["buttons"][0][0].text, btn_label)
            self.assertEqual(_btn_url(kw["buttons"][0][0]), f"https://t.me/mybot/app?startapp={expected_param}")

        # Private commands with arguments still execute CLI actions directly
        txt_add_lbl, _ = await self._run_private_cmd("/labels add 测试分组")
        self.assertIn("已新建联系人标签", txt_add_lbl)

        # 4) Scheme A bare chat/group shortcuts open corresponding Mini App tabs; with args execute CLI directly
        await self.b.on_tg_message(tg_event(-901, 22, "/remark"))
        self.assertEqual(self.b.bot.sent[-1].kwargs["buttons"][0][0].text, "好友资料")
        await self.b.on_tg_message(tg_event(-902, 23, "/remark"))
        self.assertEqual(self.b.bot.sent[-1].kwargs["buttons"][0][0].text, "群聊管理")

        for mid, cmd, btn_label, expected_tab in (
            (24, "/announce", "群公告", "announcement"),
            (25, "/groupqr", "群二维码", "qr"),
            (26, "/invite", "邀请成员", "invite"),
            (27, "/kick", "移出成员", "kick"),
            (28, "/groupname", "群聊管理", ""),
            (29, "/myname", "群聊管理", ""),
        ):
            await self.b.on_tg_message(tg_event(-902, mid, cmd))
            sent = self.b.bot.sent[-1]
            self.assertEqual(sent.text, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(sent.kwargs["buttons"][0][0].text, btn_label)
            url = _btn_url(sent.kwargs["buttons"][0][0])
            self.assertTrue(url and "?startapp=g_" in url, (cmd, url))
            if expected_tab:
                start_param = url.split("?startapp=", 1)[1]
                async with self.http.get(f"{self.base}/?tgWebAppStartParam={start_param}") as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(f'"initialTab": "{expected_tab}"', await r.text())

        # Group CLI commands with arguments & one-shot /mute, /pin still work when manually typed
        await self.b.on_tg_message(tg_event(-902, 30, "/mute"))
        self.assertIn("免打扰", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(-902, 31, "/pin"))
        self.assertIn("已置顶", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(-902, 32, "/unpin"))
        self.assertIn("取消置顶", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(-902, 33, "/myname 研发小李"))
        self.assertIn("研发小李", self.b.bot.sent[-1].text)

    async def test_directory_cache_contact_seeding_sse_invalidation_and_back_receivers(self):
        from bridge.web import load_text

        # All Mini App HTML templates wire TelegramGameProxy.receiveEvent & TelegramGameProxy_receiveEvent
        # and avoid duplicating an in-page Back button when Telegram's native BackButton is shown (`inTg`)
        for page in ("contact.html", "group.html", "directory.html", "moments.html", "history.html", "favorites.html"):
            src = load_text(page)
            self.assertIn("TelegramGameProxy.receiveEvent", src, page)
            self.assertIn("TelegramGameProxy_receiveEvent", src, page)
            self.assertIn("web_app_setup_back_button", src, page)
        self.assertIn("if (backToPrev && !inTg)", load_text("contact.html"))
        self.assertIn("if (backToPrev && !inTg)", load_text("group.html"))
        self.assertIn("else if (!inTg)", load_text("directory.html"))
        self.assertIn("backBtn.hidden = inTg || !canBack", load_text("moments.html"))
        self.assertIn("backBtn.hidden = inTg || !deep", load_text("history.html"))
        self.assertIn("backBtn.hidden = inTg || isList", load_text("favorites.html"))
        self.assertIn("wxDirCache:", load_text("directory.html"))

        # 1) Background prewarm fills directory cache, labels cache, and seeds complete friend contacts
        #    along with muted/pinned flags from list_threads
        self.daemon.add_thread(FRIEND_L, "林梅")
        self.daemon.threads[FRIEND_L].update({"muted": True, "pinned": True})
        await self.b.web_app.prewarm_directory()
        self.assertIsNotNone(self.b.web_app._directory_cache)
        self.assertIn(FRIEND_L, self.b.web_app._contact_cache)
        self.assertIn(FRIEND_A, self.b.web_app._contact_cache)

        # 2) Opening Directory & Contact Profile hits RAM cache with zero daemon calls
        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            d1 = await r.json()
        self.assertEqual(d1["counts"]["friends"], 5)
        self.assertEqual(self.daemon.http_calls, [])

        async with self.http.post(f"{self.base}/contact/u_{FRIEND_L}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            c1 = await r.json()
        self.assertEqual(c1["contact"]["displayName"], "林梅")
        self.assertTrue(c1["contact"]["muted"])
        self.assertTrue(c1["contact"]["pinned"])
        self.assertEqual(self.daemon.http_calls, [])

        # 3) SSE contact.updated (v4.4.0+) invalidates both contact & directory caches so updates appear immediately
        self.daemon.contacts[FRIEND_L]["remark"] = "林主管"
        self.daemon.contacts[FRIEND_L]["displayName"] = "林主管"
        await self.b.handle_event({
            "kind": "contact.updated",
            "data": {"contactId": FRIEND_L, "origin": "live", "source": "remote_sync"},
        })
        self.assertIsNone(self.b.web_app._directory_cache)
        self.assertNotIn(FRIEND_L, self.b.web_app._contact_cache)

        async with self.http.post(f"{self.base}/contact/u_{FRIEND_L}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            c2 = await r.json()
        self.assertEqual(c2["contact"]["displayName"], "林主管")

        # 3b) Nullable contactId clears all contact caches
        await self.b.web_app.prewarm_directory()
        self.assertIsNotNone(self.b.web_app._directory_cache)
        self.assertIn(FRIEND_L, self.b.web_app._contact_cache)
        await self.b.handle_event({"kind": "contact.updated", "data": {"contactId": None}})
        self.assertIsNone(self.b.web_app._directory_cache)
        self.assertEqual(self.b.web_app._contact_cache, {})

        # 4) SSE friend_request.updated invalidates directory cache
        await self.b.web_app.prewarm_directory()
        self.assertIsNotNone(self.b.web_app._directory_cache)
        await self.b.handle_event({"kind": "friend_request.updated", "data": {}})
        self.assertIsNone(self.b.web_app._directory_cache)

        # 5) start_background_cache runs cleanly and stops with zero ResourceWarning
        self.b.web_app.start_background_cache(interval=60.0)
        self.assertTrue(self.b.web_app._bg_prewarm_enabled)
        self.assertIsNotNone(self.b.web_app._bg_cache_task)

    async def test_v42_wecom_requests_discover_send_and_label_batch_guard(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        wecom_req_peer = "25984000009@openim"
        self.daemon.add_request(
            "req_wecom", wecom_req_peer, "周企微", "同群添加",
            direction="incoming", actionable=True, version="wv1",
        )
        self.daemon.add_request(
            "req_wx", "wxid_ordinary", "普通好友", "你好",
            direction="incoming", actionable=True, version="v1",
        )
        # Give existing WeCom contact a v4.2.0 privacyVersion to verify label_set_members still rejects it
        self.daemon.contacts[WECOM_USER]["privacyVersion"] = "w1"
        self.daemon.contacts[WECOM_USER]["privacyUnavailable"] = "ordinary_contact_required"

        # 1) Requests list flags WeCom vs ordinary requests
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": owner_init, "action": "requests"},
        ) as r:
            self.assertEqual(r.status, 200)
            req_data = await r.json()
        ticket = req_data["ticket"]
        by_id = {item["id"]: item for item in req_data["requests"]}
        self.assertTrue(by_id["req_wecom"]["isWecom"])
        self.assertFalse(by_id["req_wx"]["isWecom"])

        # 2) accept_request with chatsOnly=True for WeCom request returns 400 without calling daemon accept
        calls_before = len(self.daemon.request_calls)
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "accept_request", "requestId": "req_wecom", "chatsOnly": True},
        ) as r:
            self.assertEqual(r.status, 400)
            err = await r.json()
        self.assertIn("企业微信联系人不支持该朋友权限设置", err["error"])
        self.assertEqual(len(self.daemon.request_calls), calls_before)

        # 3) discover exposes source & isWecom for WeCom results
        self.daemon.discovery = {
            "source": "wecom",
            "recipientRef": "ref_dir_wecom",
            "contactId": None,
            "request": None,
        }
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "discover", "query": wecom_req_peer},
        ) as r:
            self.assertEqual(r.status, 200)
            disc = await r.json()
        self.assertEqual(disc["result"]["source"], "wecom")
        self.assertTrue(disc["result"]["isWecom"])

        # 4) send_request rejects chatsOnly=True for WeCom, and refreshes directory state on wecomOutcome="added"
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={
                "ticket": ticket, "action": "send_request",
                "recipientRef": "ref_dir_wecom", "greeting": "你好",
                "isWecom": True, "chatsOnly": True,
            },
        ) as r:
            self.assertEqual(r.status, 400)
            err2 = await r.json()
        self.assertIn("企业微信联系人不支持该朋友权限设置", err2["error"])

        self.daemon.contact_op = {
            "id": "ctop",
            "state": "succeeded",
            "result": {"wecomOutcome": "added", "contactId": wecom_req_peer},
        }
        self.daemon.add_contact(wecom_req_peer, "周企微", relation="friend")
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={
                "ticket": ticket, "action": "send_request",
                "recipientRef": "ref_dir_wecom", "greeting": "",
                "isWecom": True, "chatsOnly": False,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            sent = await r.json()
        self.assertEqual(sent["wecomOutcome"], "added")
        self.assertEqual(sent["addedContactId"], wecom_req_peer)
        self.assertIn("已直接添加为企业微信联系人", sent["message"])
        self.assertTrue(any(w["id"] == wecom_req_peer for w in sent["wecom"]))

        # 5) label_set_members skips WeCom contacts without calling PATCH /contacts/{wecom}
        self.daemon.http_calls.clear()
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"ticket": ticket, "action": "label_set_members", "labelId": 1, "addIds": [WECOM_USER]},
        ) as r:
            self.assertEqual(r.status, 200)
            lb_res = await r.json()
        self.assertIn("1 位未能修改", lb_res["message"])
        self.assertFalse(any(m == "PATCH" and WECOM_USER in p for m, p in self.daemon.http_calls))

        # 6) directory.html guards WeCom chatsOnly UI & handles wecomOutcome === 'added'
        dir_html = load_text("directory.html")
        self.assertIn("if (!r.isWecom) acts.appendChild(bCo);", dir_html)
        self.assertIn("data.wecomOutcome === 'added' ? 'wecom' : 'requests'", dir_html)

    async def test_v43_directory_starred_and_blocked_sections_and_tab_aliases(self):
        from bridge.web import load_text

        # 1) /contacts blocked & /contacts 黑名单 route to d_blocked
        for cmd in ("/contacts blocked", "/contacts 黑名单"):
            text, kw = await self._run_private_cmd(cmd)
            self.assertEqual(text, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(_btn_url(kw["buttons"][0][0]), "https://t.me/mybot/app?startapp=d_blocked")

        owner_init = _make_init_data(self.bot_token, 999)

        # 2) Starred friends & starred WeCom are flagged; blocked ordinary & WeCom move to blocked[]
        blocked_wx = "wxid_blocked_friend"
        blocked_wc = "25984000099@openim"
        self.daemon.contacts[FRIEND_L]["starred"] = True
        self.daemon.contacts[FRIEND_L]["blocked"] = False
        self.daemon.contacts[WECOM_USER]["starred"] = True
        self.daemon.contacts[WECOM_USER]["blocked"] = False
        self.daemon.add_contact(
            blocked_wx, "拉黑甲", alias="blk_a", relation="friend",
            privacyVersion="v1", labels=[{"id": 1, "name": "同事"}], starred=False, blocked=True,
        )
        self.daemon.add_contact(
            blocked_wc, "拉黑企微", relation="friend",
            classification={"category": "openim", "openIm": {"wordings": [{"languageId": 1, "text": "某公司"}]}},
            privacyVersion="v1", starred=False, blocked=True,
        )
        # Also include blocked_wc in threads so _record_wecom must ignore already-blocked entries
        self.daemon.add_thread(blocked_wc, "拉黑企微", kind="direct")
        self.b.web_app.invalidate_directory()

        async with self.http.post(f"{self.base}/directory/blocked/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()

        friend_ids = {f["id"] for f in data["friends"]}
        wecom_ids = {w["id"] for w in data["wecom"]}
        blocked_ids = {b["id"] for b in data["blocked"]}
        self.assertNotIn(blocked_wx, friend_ids)
        self.assertNotIn(blocked_wc, wecom_ids)
        self.assertEqual(blocked_ids, {blocked_wx, blocked_wc})
        self.assertEqual(data["counts"]["starred"], 2)  # FRIEND_L + WECOM_USER
        self.assertEqual(data["counts"]["blocked"], 2)
        # Label count for "同事" (id=1) counts only non-blocked FRIEND_L (not blocked_wx)
        lb1 = next(lb for lb in data["labels"] if lb["id"] == 1)
        self.assertEqual(lb1["count"], 1)

        # Can open a blocked contact's profile directly from directory to unblock them
        async with self.http.post(
            f"{self.base}/directory/blocked/data",
            json={"ticket": data["ticket"], "action": "open_contact", "uid": blocked_wx},
        ) as r:
            self.assertEqual(r.status, 200)
            opened = await r.json()
        self.assertIn(f"c_u_{blocked_wx}", opened["pageUrl"])

        # 3) directory.html includes starred top section, ☆ rail anchor, and blocked sub-view
        dir_html = load_text("directory.html")
        for needle in ("星标朋友", "az-sec-star", "renderBlockedView", "fn-icon blocked"):
            self.assertIn(needle, dir_html)
        self.assertNotIn("backdrop-filter", dir_html)

    async def test_v43_directory_folded_groups_placeholder_guard_and_thread_seeding(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Folded group, folded direct thread, and @placeholder_foldgroup holder row
        self.daemon.add_thread(ROOM_SAVED, "读书会", kind="group")
        self.daemon.threads[ROOM_SAVED].update({"muted": True, "folded": True})
        self.daemon.add_thread(FRIEND_L, "林梅", kind="direct")
        self.daemon.threads[FRIEND_L].update({"muted": True, "pinned": False, "folded": True})
        self.daemon.add_thread("@placeholder_foldgroup", "折叠的群聊", kind="direct")
        self.b.web_app.invalidate_directory()
        self.b.web_app.invalidate_contact(FRIEND_L)

        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()

        self.assertEqual(data["counts"]["foldedGroups"], 1)
        by_gid = {g["id"]: g for g in data["groups"]}
        self.assertTrue(by_gid[ROOM_SAVED]["folded"])
        # @placeholder_foldgroup must never appear in any bucket
        all_ids = {
            item["id"]
            for bucket in ("friends", "groups", "officialAccounts", "wecom", "blocked")
            for item in data[bucket]
        }
        self.assertNotIn("@placeholder_foldgroup", all_ids)

        # 2) Contact cache was pre-seeded with folded=True so opening profile needs zero daemon calls
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/contact/u_{FRIEND_L}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            c_data = await r.json()
        self.assertTrue(c_data["contact"]["canFold"])
        self.assertTrue(c_data["contact"]["folded"])
        self.assertEqual(self.daemon.http_calls, [])

        # 3) directory.html includes folded groups tab & badge
        dir_html = load_text("directory.html")
        for needle in ("foldedGroups", "已折叠", "当前没有已折叠的群聊"):
            self.assertIn(needle, dir_html)
        self.assertNotIn("backdrop-filter", dir_html)

    async def test_signed_keyboard_webapp_auth_and_subpage_jumps_with_app_name_set(self):
        from urllib.parse import parse_qs, urlsplit

        # Keep app_name configured (Simulating Telegram Keyboard Button SimpleWebView with empty initData)
        self.assertEqual(self.b.web_app.app_name, "app")
        dir_url = self.b.web_app.directory_link(tab="main", signed=True)
        self.assertTrue(dir_url.startswith("https://example.com/wxcall/directory/main?sig="))
        dir_sig = parse_qs(urlsplit(dir_url).query)["sig"][0]

        # 1) HTML shell includes tgWebAppVersion persistence so sub-pages stay inTg=true without initData
        async with self.http.get(f"{self.base}/directory/main?sig={dir_sig}") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("tgWebAppVersion", html_page)
            self.assertIn(f'"sig": "{dir_sig}"', html_page)

        # 2) Valid sig works with empty initData AND with expired/invalid cached initData,
        #    while non-owner valid initData is still rejected and bad sig is rejected.
        async with self.http.post(f"{self.base}/directory/main/data", json={"sig": "wrong_sig"}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": _make_init_data(self.bot_token, 12345), "sig": dir_sig},
        ) as r:
            self.assertEqual(r.status, 403)
            self.assertIn("只有桥接账号本人", (await r.json())["error"])
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": "stale_invalid_init_data", "sig": dir_sig},
        ) as r:
            self.assertEqual(r.status, 200)
            dir_data = await r.json()
        dir_ticket = dir_data["ticket"]
        self.assertTrue(dir_ticket)

        # 3) Directory -> Contact -> Moments jump chain preserves HMAC sig when initData is empty
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"sig": dir_sig, "ticket": dir_ticket, "action": "open_contact", "uid": FRIEND_L},
        ) as r:
            self.assertEqual(r.status, 200)
            contact_jump = (await r.json())["pageUrl"]
        self.assertTrue(contact_jump.startswith(f"/wxcall/contact/u_{FRIEND_L}?sig="))
        self.assertTrue(contact_jump.endswith("&back=1"))
        contact_sig = parse_qs(urlsplit(contact_jump).query)["sig"][0]

        async with self.http.post(f"{self.base}/contact/u_{FRIEND_L}/data", json={"sig": contact_sig}) as r:
            self.assertEqual(r.status, 200)
            contact_data = await r.json()
        moments_jump = contact_data["contact"]["momentsPageUrl"]
        self.assertTrue(moments_jump.startswith(f"/wxcall/moments/a_{FRIEND_L}?sig="))
        self.assertTrue(moments_jump.endswith("&back=1"))
        moments_sig = parse_qs(urlsplit(moments_jump).query)["sig"][0]
        orig_moments = self.b.wx.moments

        async def _fake_moments(**_kw):
            return {"items": [], "hasMore": False}

        self.b.wx.moments = _fake_moments
        try:
            async with self.http.post(f"{self.base}/moments/a_{FRIEND_L}/data", json={"sig": moments_sig}) as r:
                self.assertEqual(r.status, 200)
        finally:
            self.b.wx.moments = orig_moments

        # 4) Directory -> Group -> Member Contact jump chain also preserves HMAC sig
        self.daemon.group_members[ROOM_SAVED] = [
            {"id": SELF_ID, "displayName": "我"},
            {"id": FRIEND_L, "displayName": "林梅"},
        ]
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"sig": dir_sig, "ticket": dir_ticket, "action": "open_group", "room": ROOM_SAVED},
        ) as r:
            self.assertEqual(r.status, 200)
            group_jump = (await r.json())["pageUrl"]
        self.assertTrue(group_jump.startswith("/wxcall/group/r_101?sig="))
        self.assertTrue(group_jump.endswith("&back=1"))
        group_sig = parse_qs(urlsplit(group_jump).query)["sig"][0]
        async with self.http.post(f"{self.base}/group/r_101/data", json={"sig": group_sig}) as r:
            self.assertEqual(r.status, 200)
            group_ticket = (await r.json())["ticket"]
        async with self.http.post(
            f"{self.base}/group/r_101/data",
            json={"sig": group_sig, "ticket": group_ticket, "action": "open_contact", "uid": FRIEND_L},
        ) as r:
            self.assertEqual(r.status, 200)
            member_jump = (await r.json())["pageUrl"]
        self.assertTrue(member_jump.startswith(f"/wxcall/contact/u_{FRIEND_L}?sig="))
        self.assertTrue(member_jump.endswith("&back=1"))

    async def test_wecom_list_excludes_non_contact_group_members_threads_and_kefu(self):
        # Non-friend WeCom group members (local_type=6, flag&1=0 -> relation=non_contact),
        # unknown-relation rows, lingering direct threads of removed WeCom users, and
        # WeCom customer service (@kefu.openim) must NOT appear in "企业微信联系人" or "friends".
        grp_member = "7881300001@openim"
        unknown_wc = "7881300002@openim"
        thread_only_wc = "7881300003@openim"
        removed_wc = "7881300006@openim"
        kefu_non = "7881300004@kefu.openim"
        kefu_friend = "7881300005@kefu.openim"

        self.daemon.add_contact(
            grp_member, "群成员甲", relation="non_contact",
            classification={"category": "openim"},
        )
        self.daemon.add_contact(
            unknown_wc, "关系未知企微", relation="unknown",
            classification={"category": "openim"},
        )
        self.daemon.add_thread(thread_only_wc, "历史会话企微", kind="direct")
        self.daemon.missing_contacts.add(thread_only_wc)
        self.daemon.add_contact(
            removed_wc, "已删企微好友", relation="non_contact",
            classification={"category": "openim"},
        )
        self.daemon.add_thread(removed_wc, "已删企微好友", kind="direct")
        self.daemon.add_contact(
            kefu_non, "客服甲", relation="non_contact",
            classification={"category": "openim_customer_service"},
        )
        self.daemon.add_contact(
            kefu_friend, "客服乙", relation="friend",
            classification={"category": "openim_customer_service"},
        )
        # Saved WeCom friend with a direct thread still keeps its muted/pinned prefs
        self.daemon.contacts[WECOM_USER]["privacyVersion"] = "w1"
        self.daemon.add_thread(WECOM_USER, "陈经理", kind="direct")
        self.daemon.threads[WECOM_USER].update({"muted": True, "pinned": True})

        self.daemon.contact_searches.clear()
        self.b.web_app.invalidate_directory()
        self.b.web_app.invalidate_contact(WECOM_USER)

        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/wecom/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()

        wecom_ids = [w["id"] for w in data["wecom"]]
        friend_ids = {f["id"] for f in data["friends"]}
        blocked_ids = {b["id"] for b in data["blocked"]}
        self.assertEqual(wecom_ids, [WECOM_USER])
        self.assertEqual(data["counts"]["wecom"], 1)
        for excluded in (grp_member, unknown_wc, thread_only_wc, removed_wc, kefu_non, kefu_friend):
            self.assertNotIn(excluded, wecom_ids)
            self.assertNotIn(excluded, friend_ids)
            self.assertNotIn(excluded, blocked_ids)

        # No relation="all" search for @openim was issued
        self.assertFalse(
            any(
                p.get("search") == "@openim" and p.get("relation") == "all"
                for p in self.daemon.contact_searches
            )
        )
        # Thread prefs are still seeded onto the saved WeCom friend's contact cache
        cached = self.b.web_app._contact_cache.get(WECOM_USER)
        self.assertIsNotNone(cached)
        self.assertTrue(cached[0].get("_threadMuted"))
        self.assertTrue(cached[0].get("_threadPinned"))

    async def test_groups_list_enriches_minimal_catalog_and_excludes_left_groups(self):
        # Simulate real agent-wechat: GET /groups omits isInGroup, savedToContacts, remark, muted;
        # GET /groups/{id} returns full group details (or group_contact_unavailable for removed WeCom groups).
        left_room = "9834973782@chatroom"
        removed_wecom_room = "505@im.chatroom"
        active_wecom_room = "606@im.chatroom"
        transient_err_room = "707@chatroom"

        self.daemon.groups[ROOM_SAVED].update({
            "remark": "核心群备注",
            "savedToContacts": True,
            "muted": True,
            "isInGroup": True,
        })
        self.daemon.add_group(
            left_room, "熊教官跨境人才孵化第二期",
            isInGroup=False, savedToContacts=False, muted=True,
        )
        self.daemon.threads[left_room].update({"muted": True, "folded": True})
        self.daemon.add_group(removed_wecom_room, "已退企微群", isInGroup=None, savedToContacts=False)
        self.daemon.group_detail_errors[removed_wecom_room] = (409, "group_contact_unavailable")
        self.daemon.add_group(active_wecom_room, "活跃企微群", isInGroup=None, savedToContacts=False)
        self.daemon.add_group(transient_err_room, "临时失败群", isInGroup=True, savedToContacts=False)
        self.daemon.group_detail_errors[transient_err_room] = (503, "unavailable")

        self.daemon.minimal_group_list = True
        self.b.web_app.invalidate_directory()

        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()

        by_gid = {g["id"]: g for g in data["groups"]}
        # Exited @chatroom (isInGroup=False) and removed @im.chatroom (group_contact_unavailable) are excluded
        self.assertNotIn(left_room, by_gid)
        self.assertNotIn(removed_wecom_room, by_gid)
        # Active @chatroom, active @im.chatroom (isInGroup=None), and transient-error fallback remain
        self.assertIn(ROOM_SAVED, by_gid)
        self.assertIn(ROOM_OTHER, by_gid)
        self.assertIn(active_wecom_room, by_gid)
        self.assertIn(transient_err_room, by_gid)
        # Enriched metadata from GET /groups/{id} populates savedToContacts, remark, muted, and counts
        self.assertTrue(by_gid[ROOM_SAVED]["savedToContacts"])
        self.assertEqual(by_gid[ROOM_SAVED]["remark"], "核心群备注")
        self.assertEqual(by_gid[ROOM_SAVED]["name"], "核心群备注")
        self.assertTrue(by_gid[ROOM_SAVED]["muted"])
        self.assertEqual(data["counts"]["savedGroups"], 1)
        self.assertEqual(data["counts"]["groups"], len(data["groups"]))
        # Folded count excludes the exited folded group
        self.assertEqual(data["counts"]["foldedGroups"], 0)
        # Saved group sorts first
        self.assertEqual(data["groups"][0]["id"], ROOM_SAVED)

        # SSE contact.updated for a group ID invalidates both _group_cache and _directory_cache
        self.b.web_app._group_cache[active_wecom_room] = (({"id": active_wecom_room, "isInGroup": True}, [], False), time.monotonic())
        await self.b.handle_event({"kind": "contact.updated", "data": {"contactId": active_wecom_room}})
        self.assertNotIn(active_wecom_room, self.b.web_app._group_cache)
        self.assertNotIn(active_wecom_room, self.b.web_app._group_meta_cache)
        self.assertIsNone(self.b.web_app._directory_cache)

    async def test_group_meta_cache_avoids_n_plus_1_refetch_and_aborts_on_profile_unavailable(self):
        left_room = "9834973782@chatroom"
        removed_wecom_room = "505@im.chatroom"
        transient_err_room = "707@chatroom"

        self.daemon.groups[ROOM_SAVED].update({
            "remark": "核心群初版",
            "savedToContacts": True,
            "muted": True,
            "isInGroup": True,
        })
        self.daemon.groups[ROOM_OTHER].update({
            "savedToContacts": False,
            "muted": False,
            "isInGroup": True,
        })
        self.daemon.add_group(left_room, "已退群", isInGroup=False, savedToContacts=False)
        self.daemon.add_group(removed_wecom_room, "已删企微群", isInGroup=None, savedToContacts=False)
        self.daemon.group_detail_errors[removed_wecom_room] = (409, "group_contact_unavailable")
        self.daemon.add_group(transient_err_room, "临时失败群", isInGroup=True, savedToContacts=False)
        self.daemon.group_detail_errors[transient_err_room] = (503, "unavailable")

        self.daemon.minimal_group_list = True
        self.b.web_app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)

        def _group_detail_calls() -> list[str]:
            return [
                p.rsplit("/groups/", 1)[1]
                for m, p in self.daemon.http_calls
                if m == "GET" and "/groups/" in p and "/members" not in p
            ]

        # 1) Cold load enriches every group once and caches metadata (including left/removed negative entries)
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            first = await r.json()
        self.assertEqual(
            set(_group_detail_calls()),
            {ROOM_SAVED, ROOM_OTHER, left_room, removed_wecom_room, transient_err_room},
        )
        self.assertNotIn(left_room, {g["id"] for g in first["groups"]})
        self.assertNotIn(removed_wecom_room, {g["id"] for g in first["groups"]})
        self.assertNotIn(transient_err_room, self.b.web_app._group_meta_cache)

        # 2) Directory-only invalidation reuses _group_meta_cache (no refetch for cached active/left/removed groups)
        self.b.web_app.invalidate_directory()
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            second = await r.json()
        self.assertEqual(_group_detail_calls(), [transient_err_room])
        self.assertEqual({g["id"] for g in second["groups"]}, {ROOM_SAVED, ROOM_OTHER, transient_err_room})

        # 3) SSE group.updated invalidates only that single group's meta entry
        self.daemon.groups[ROOM_SAVED]["remark"] = "核心群新版"
        await self.b.handle_event({"kind": "group.updated", "data": {"groupId": ROOM_SAVED}})
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            third = await r.json()
        self.assertEqual(set(_group_detail_calls()), {ROOM_SAVED, transient_err_room})
        by_gid = {g["id"]: g for g in third["groups"]}
        self.assertEqual(by_gid[ROOM_SAVED]["remark"], "核心群新版")

        # 4) Explicit refresh=True forces group detail re-fetch
        self.daemon.http_calls.clear()
        async with self.http.post(
            f"{self.base}/directory/groups/data",
            json={"initData": owner_init, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(
            set(_group_detail_calls()),
            {ROOM_SAVED, ROOM_OTHER, left_room, removed_wecom_room, transient_err_room},
        )

        # 5) Systemic 409 profile_unavailable during group enrichment aborts remaining detail fetches cleanly
        for i in range(12):
            gid = f"900{i}@chatroom"
            self.daemon.add_group(gid, f"批量群{i}", isInGroup=True, savedToContacts=False)
            self.daemon.group_detail_errors[gid] = (409, "profile_unavailable")
        self.daemon.group_detail_errors[ROOM_SAVED] = (409, "profile_unavailable")
        self.daemon.group_detail_errors[ROOM_OTHER] = (409, "profile_unavailable")
        self.b.web_app.invalidate_all_caches()
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            aborted = await r.json()
        # Concurrency is capped at 4, so abort trips well before hitting all 17 groups
        self.assertLessEqual(len(_group_detail_calls()), 6)
        self.assertIn("9000@chatroom", {g["id"] for g in aborted["groups"]})
        self.assertNotIn("9000@chatroom", self.b.web_app._group_meta_cache)

    async def test_prewarm_online_guard_profile_unavailable_backoff_and_idle_cache_pruning(self):
        # 1) Offline/signed_out wx_state skips prewarm even when wx_ready is still True
        self.b.wx_ready = True
        for offline_state in ("signed_out", "disconnected"):
            self.b.wx_state = offline_state
            self.b.web_app.invalidate_directory()
            self.daemon.http_calls.clear()
            await self.b.web_app.prewarm_directory()
            self.assertEqual(self.daemon.http_calls, [])
            self.assertIsNone(self.b.web_app._directory_cache)

        # 2) maybe_prewarm_directory(only_if_active=True) skips cold accounts that never opened directory
        self.b.wx_state = "online"
        self.b.web_app._bg_prewarm_enabled = True
        self.b.web_app._directory_last_used_at = 0.0
        self.daemon.http_calls.clear()
        self.b.web_app.maybe_prewarm_directory(only_if_active=True)
        self.assertEqual(self.b.web_app._tasks, set())
        self.assertEqual(self.daemon.http_calls, [])

        # 3) Transient 409 profile_unavailable puts prewarm into exponential backoff; explicit HTTP fetch recovers
        orig_handler = self.daemon.handler

        def profile_unavail_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and (
                request.url.path.endswith("/contacts") or request.url.path.endswith("/groups")
            ):
                return httpx.Response(409, json={"error": {"code": "profile_unavailable"}})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(profile_unavail_handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.web_app.invalidate_directory()
        self.daemon.http_calls.clear()
        await self.b.web_app.prewarm_directory()
        self.assertIsNone(self.b.web_app._directory_cache)
        self.assertEqual(self.b.web_app._directory_prewarm_failures, 1)
        self.assertGreater(self.b.web_app._directory_prewarm_backoff_until, time.monotonic())

        # Second prewarm call during backoff makes zero daemon requests
        self.daemon.http_calls.clear()
        await self.b.web_app.prewarm_directory()
        self.assertEqual(self.daemon.http_calls, [])

        # Restore healthy daemon: explicit Mini App load succeeds and clears backoff
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(orig_handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.b.web_app._directory_prewarm_failures, 0)
        self.assertEqual(self.b.web_app._directory_prewarm_backoff_until, 0.0)
        self.assertTrue(self.b.web_app._is_directory_recently_used())

        # 4) Idle pruning drops expired directory & group-meta caches
        old_ts = time.monotonic() - 7200.0
        self.b.web_app._directory_cache = ({"dummy": True}, old_ts)
        self.b.web_app._group_meta_cache["old@chatroom"] = ({"isInGroup": True}, "1", old_ts)
        self.b.web_app._group_meta_cache["fresh@chatroom"] = ({"isInGroup": True}, "1", time.monotonic())
        self.b.web_app._prune_idle_directory_caches()
        self.assertIsNone(self.b.web_app._directory_cache)
        self.assertNotIn("old@chatroom", self.b.web_app._group_meta_cache)
        self.assertIn("fresh@chatroom", self.b.web_app._group_meta_cache)

    async def test_large_directory_preserves_hot_cache_supports_over_8000_uids_gzips_and_chunks_ui(self):
        from bridge.web import load_text
        from bridge.webapp.contacts import _CONTACT_CACHE_MAX

        # Populate > 1,000 friends to exercise thread offloading, gzip encoding, and LRU preservation
        for i in range(1050):
            self.daemon.add_contact(
                f"wxid_scale_{i:04d}",
                f"联系人{i:04d}",
                alias=f"scale_{i:04d}",
                relation="friend",
                privacyVersion="v1",
            )
        hot_uid = "wxid_hot_existing"
        self.b.web_app._seed_contact_cache(hot_uid, {"id": hot_uid, "displayName": "常用好友", "privacyVersion": "v9"})
        self.b.web_app.invalidate_directory()

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Gzip compression enabled when Accept-Encoding includes gzip
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": owner_init},
            headers={"Accept-Encoding": "gzip"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(r.headers.get("Vary"), "Accept-Encoding")
            gz_data = await r.json()
        self.assertEqual(gz_data["counts"]["friends"], 1055)

        # 2) Uncompressed JSON when client requests identity encoding
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": owner_init},
            headers={"Accept-Encoding": "identity"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertIsNone(r.headers.get("Content-Encoding"))
            raw_data = await r.json()
        self.assertEqual(raw_data["counts"]["friends"], 1055)

        # 3) Existing hot contact was preserved (not evicted by bulk directory seeding) and cache stays bounded
        self.assertIn(hot_uid, self.b.web_app._contact_cache)
        self.assertLessEqual(len(self.b.web_app._contact_cache), _CONTACT_CACHE_MAX)

        # 4) Snapshot allowed UIDs support > 8,000 contacts without random truncation
        bulk_uids = frozenset(f"wxid_bulk_{i}" for i in range(9500))
        self.b.web_app._directory_snapshot_allowed = bulk_uids
        self.assertTrue(self.b.web_app._is_directory_uid_allowed("main", "wxid_bulk_0"))
        self.assertTrue(self.b.web_app._is_directory_uid_allowed("main", "wxid_bulk_4750"))
        self.assertTrue(self.b.web_app._is_directory_uid_allowed("main", "wxid_bulk_9499"))
        self.assertFalse(self.b.web_app._is_directory_uid_allowed("main", "wxid_not_in_dir"))

        # 5) Frontend directory.html uses lazy/chunked rendering & keeps invariants
        dir_html = load_text("directory.html")
        for needle in (
            "renderChunkedList",
            "azSectionHydrators",
            "MAIN_LAZY_THRESHOLD",
            "DIR_CACHE_MAX_ITEMS",
            "setCheckCircleState",
            "requestAnimationFrame",
            "avatarQueue",
            "AVATAR_CONCURRENCY",
            "progressive: true",
            "summaryGroups",
            "partialNotice",
        ):
            self.assertIn(needle, dir_html)
        self.assertNotIn("backdrop-filter", dir_html)

    async def test_progressive_directory_fast_small_slow_preview_poll_and_sqlite_snapshot(self):
        app = self.b.web_app
        owner_init = _make_init_data(self.bot_token, 999)
        url = f"{self.base}/directory/main/data"

        # 1) Small/fast account completes in one single progressive HTTP call with no preview double-fetch
        self.daemon.http_calls.clear()
        async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
            self.assertEqual(r.status, 200)
            fast = await r.json()
        self.assertFalse(fast.get("pending"))
        self.assertEqual(fast["counts"]["friends"], 5)
        saved_raw = self.b.store.get("directory:v1")
        self.assertTrue(saved_raw)
        self.assertNotIn(fast["ticket"], saved_raw)
        # Only one list_contacts(friend) + one list_contacts(gh_) — no extra preview page
        contact_gets = [p for m, p in self.daemon.http_calls if m == "GET" and p.endswith("/contacts")]
        self.assertEqual(len(contact_gets), 2)

        # 2) Clean restart hits fresh persisted bridge.db snapshot with zero daemon HTTP calls
        app._directory_cache = None
        app._directory_dirty = False
        app._directory_job = None
        self.daemon.http_calls.clear()
        async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
            self.assertEqual(r.status, 200)
            restarted = await r.json()
        self.assertFalse(restarted.get("pending"))
        self.assertEqual(self.daemon.http_calls, [])
        self.assertIn(restarted["ticket"], restarted["friends"][0]["avatarUrl"])

        # 3) Cold slow start (no snapshot yet) returns 1-page preview quickly, then poll finishes full load
        self.b.store.set("directory:v1", "")
        app.invalidate_all_caches()
        self.daemon.minimal_group_list = True
        ready = asyncio.Event()
        orig_list_groups = self.b.wx.list_groups

        async def slow_groups(**kw):
            if kw.get("max_pages", 15) > 1:
                await ready.wait()
            return await orig_list_groups(**kw)

        self.b.wx.list_groups = slow_groups
        try:
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                self.assertEqual(r.status, 200)
                preview = await r.json()
            self.assertTrue(preview.get("pending"))
            self.assertTrue(preview.get("preview"))
            self.assertTrue(preview.get("summaryGroups"))
            self.assertTrue(preview["friends"])
            self.assertTrue(preview["groups"])
            # Preview must not have run GET /groups/{id}
            self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))

            ready.set()
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": True}) as r:
                self.assertEqual(r.status, 200)
                full = await r.json()
            self.assertFalse(full.get("pending"))
            self.assertEqual(full["counts"]["friends"], 5)
            self.assertEqual(full["counts"]["groups"], 2)
        finally:
            self.b.wx.list_groups = orig_list_groups

        # 4) Dirty state (after live contact edit) serves disk snapshot as preview while refreshing fresh data
        self.daemon.contacts[FRIEND_L]["remark"] = "林总监"
        self.daemon.contacts[FRIEND_L]["displayName"] = "林总监"
        await self.b.handle_event({"kind": "contact.updated", "data": {"contactId": FRIEND_L}})
        self.assertTrue(app._directory_dirty)
        ready2 = asyncio.Event()

        async def slow_groups_2(**kw):
            await ready2.wait()
            return await orig_list_groups(**kw)

        self.b.wx.list_groups = slow_groups_2
        try:
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                self.assertEqual(r.status, 200)
                stale_prev = await r.json()
            self.assertTrue(stale_prev.get("pending"))
            self.assertTrue(stale_prev.get("preview"))
            ready2.set()
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": True}) as r:
                self.assertEqual(r.status, 200)
                refreshed = await r.json()
            self.assertFalse(refreshed.get("pending"))
            by_id = {f["id"]: f for f in refreshed["friends"]}
            self.assertEqual(by_id[FRIEND_L]["name"], "林总监")
        finally:
            self.b.wx.list_groups = orig_list_groups

        # 5) Switching WeChat account ignores previous account's persisted snapshot
        app._directory_cache = None
        app._directory_dirty = False
        self.b._self_wxid = "wxid_different_account"
        self.daemon.http_calls.clear()
        async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
            self.assertEqual(r.status, 200)
        self.assertTrue(self.daemon.http_calls)

    async def test_adaptive_group_summary_mode_above_200_groups_and_group_open_backfill(self):
        self.daemon.minimal_group_list = True
        self.daemon.groups[ROOM_SAVED].update({
            "remark": "点开后回填备注",
            "savedToContacts": True,
            "muted": True,
            "isInGroup": True,
        })
        for i in range(205):
            self.daemon.add_group(f"880{i}@chatroom", f"大群{i}", isInGroup=True, savedToContacts=False)

        self.b.web_app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)

        # 1) > 200 uncached minimal groups skips N+1 GET /groups/{id} storm and flags summaryGroups=True
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertTrue(data["summaryGroups"])
        self.assertEqual(data["counts"]["groups"], 207)
        self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))

        # 2) Opening a single Group Mini App backfills _group_meta_cache for subsequent directory loads
        self.daemon.group_members[ROOM_SAVED] = [{"id": SELF_ID, "displayName": "我"}]
        async with self.http.post(f"{self.base}/group/r_101/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
        self.assertIn(ROOM_SAVED, self.b.web_app._group_meta_cache)

        self.b.web_app.invalidate_directory()
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data2 = await r.json()
        self.assertTrue(data2["summaryGroups"])
        self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))
        by_gid = {g["id"]: g for g in data2["groups"]}
        self.assertTrue(by_gid[ROOM_SAVED]["savedToContacts"])
        self.assertEqual(by_gid[ROOM_SAVED]["remark"], "点开后回填备注")

    async def test_directory_avatar_cache_only_negative_cache_burst_bound_and_account_isolation(self):
        app = self.b.web_app
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            ticket = (await r.json())["ticket"]

        # 1) Directory avatar endpoint uses cache-only lookup (204 on miss, never triggers POST /refresh)
        self.daemon.avatar_refresh_requests.clear()
        self.daemon.http_calls.clear()
        async with self.http.get(f"{self.base}/directory/main/avatar/{FRIEND_C}?ticket={ticket}") as r:
            self.assertEqual(r.status, 204)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])
        self.assertIn(FRIEND_C, app._avatar_missing)

        # Second request hits 404 negative cache with zero daemon calls
        self.daemon.http_calls.clear()
        async with self.http.get(f"{self.base}/directory/main/avatar/{FRIEND_C}?ticket={ticket}") as r:
            self.assertEqual(r.status, 204)
        self.assertEqual(self.daemon.http_calls, [])

        # SSE contact.updated clears negative cache for that contact
        await self.b.handle_event({"kind": "contact.updated", "data": {"contactId": FRIEND_C}})
        self.assertNotIn(FRIEND_C, app._avatar_missing)

        # 2) Transient timeouts do not poison negative cache; 404s do
        seen_methods: list[str] = []

        def flaky_avatar_handler(request: httpx.Request) -> httpx.Response:
            seen_methods.append(request.method)
            if request.url.path.endswith("/missing_u"):
                return httpx.Response(404)
            if request.url.path.endswith("/slow_u"):
                raise httpx.ReadTimeout("slow")
            return httpx.Response(200, content=AVATAR, headers={"Content-Type": "image/png"})

        old_http = self.b.wx.http
        async with httpx.AsyncClient(transport=httpx.MockTransport(flaky_avatar_handler)) as client:
            self.b.wx.http = client
            try:
                for _ in range(2):
                    self.assertIsNone(await app._get_history_avatar("missing_u", cache_only=True))
                    self.assertIsNone(await app._get_history_avatar("slow_u", cache_only=True))
                    got = await app._get_history_avatar("found_u", cache_only=True)
                    self.assertEqual(got, (AVATAR, "image/png"))
                # missing_u: 1 GET (2nd hit negative cache), found_u: 1 GET (2nd hit RAM cache), slow_u: 2 GETs
                self.assertEqual(seen_methods, ["GET"] * 4)
                self.assertIn("missing_u", app._avatar_missing)
                self.assertNotIn("slow_u", app._avatar_missing)
                self.assertIn("found_u", app._avatar_cache)
            finally:
                self.b.wx.http = old_http

        # 3) Account identity switch clears both positive & negative avatar caches
        self.b._self_wxid = "wxid_switched_account"
        self.daemon.http_calls.clear()
        self.assertIsNone(await app._get_history_avatar("missing_u", cache_only=True))
        self.assertNotIn("found_u", app._avatar_cache)
        self.assertTrue(self.daemon.http_calls)

        # 4) Burst of 100 concurrent cache_only lookups is strictly bounded (peak <= 8, inflight <= 8, singleflight)
        app._avatar_cache.clear()
        app._avatar_missing.clear()
        active = peak = 0
        fetched: list[str] = []
        orig_cached_avatar = self.b.wx.cached_avatar

        async def tracked_cached_avatar(uid: str) -> bytes | None:
            nonlocal active, peak
            fetched.append(uid)
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return AVATAR

        self.b.wx.cached_avatar = tracked_cached_avatar
        try:
            ids = ["same_u"] * 10 + [f"burst_{i}" for i in range(90)]
            await asyncio.gather(*(app._get_history_avatar(uid, cache_only=True) for uid in ids))
            self.assertLessEqual(peak, 8)
            self.assertEqual(fetched.count("same_u"), 1)
            self.assertLessEqual(len(fetched), 8)
            self.assertFalse(app._avatar_fetches)
        finally:
            self.b.wx.cached_avatar = orig_cached_avatar

    async def test_directory_stable_ticket_avatar_etag_304_and_return_cache_markers(self):
        import time as _time
        from unittest.mock import patch
        from bridge.web import load_text
        from bridge.webapp.auth import make_handoff_ticket

        app = self.b.web_app
        url = f"{self.base}/directory/main/data"
        base_t = float((int(_time.time()) // 600) * 600)
        t1 = base_t + 20.0
        t2 = base_t + 55.0
        t3 = base_t + 650.0
        owner_init = _make_init_data(self.bot_token, 999, auth_date=int(t1))

        # 1) Repeated loads within the same 10-minute bucket (even with empty incoming ticket)
        #    reuse the exact same ticket and avatar URLs so browser HTTP cache hits on Back navigation
        with patch("bridge.webapp.directory.time.time", return_value=t1):
            async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
                self.assertEqual(r.status, 200)
                d1 = await r.json()
        with patch("bridge.webapp.directory.time.time", return_value=t2):
            async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
                self.assertEqual(r.status, 200)
                d2 = await r.json()
        self.assertEqual(d1["ticket"], d2["ticket"])
        self.assertEqual(d1["friends"][0]["avatarUrl"], d2["friends"][0]["avatarUrl"])

        # 2) Passing the saved ticket keeps it stable even across a 10-minute bucket boundary (>=600s left)
        with patch("bridge.webapp.directory.time.time", return_value=t3):
            async with self.http.post(
                url, json={"initData": owner_init, "ticket": d1["ticket"], "progressive": True},
            ) as r:
                self.assertEqual(r.status, 200)
                d3 = await r.json()
        self.assertEqual(d3["ticket"], d1["ticket"])

        # 3) Near-expiry ticket (<600s remaining) rotates cleanly to a new bucketed ticket
        near_exp = make_handoff_ticket("d:main", self.bot_token, ttl=300.0, now=t3)
        with patch("bridge.webapp.directory.time.time", return_value=t3):
            rotated = app._stable_directory_ticket("main", near_exp)
        self.assertNotEqual(rotated, near_exp)

        # 4) Manual sync_contacts mints a fresh ticket so updated avatars bypass stale browser cache
        with patch("bridge.webapp.directory.time.time", return_value=t2):
            async with self.http.post(
                url, json={"initData": owner_init, "ticket": d1["ticket"], "action": "sync_contacts"},
            ) as r:
                self.assertEqual(r.status, 200)
                synced = await r.json()
        self.assertNotEqual(synced["ticket"], d1["ticket"])

        # 5) Directory avatar endpoint returns Cache-Control max-age=1800, ETag, and handles 304
        async with self.http.post(url, json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            live_ticket = (await r.json())["ticket"]
        av_url = f"{self.base}/directory/main/avatar/{FRIEND_L}?ticket={live_ticket}"
        async with self.http.get(av_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Cache-Control"), "private, max-age=1800")
            etag = r.headers.get("ETag")
            self.assertTrue(etag and etag.startswith('"') and etag.endswith('"'))
            self.assertEqual(await r.read(), AVATAR)

        async with self.http.get(av_url, headers={"If-None-Match": etag}) as r:
            self.assertEqual(r.status, 304)
            self.assertEqual(r.headers.get("ETag"), etag)
            self.assertEqual(r.headers.get("Cache-Control"), "private, max-age=1800")
            self.assertEqual(await r.read(), b"")

        async with self.http.get(av_url, headers={"If-None-Match": '"mismatch"'}) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)

        # 6) Frontend HTML wires ticket/avatar persistence, warm direct mount, and unchanged-state skip
        dir_html = load_text("directory.html")
        for needle in (
            "wxDirTicket:",
            "wxDirAvatars:",
            "isWarmAvatar",
            "mountDirectAvatar",
            "dirStateSignature",
            "flushWarmAvatars",
            "flushCachedDir",
        ):
            self.assertIn(needle, dir_html)
        self.assertNotIn("backdrop-filter", dir_html)

    async def test_directory_seven_day_snapshot_stale_fallback_and_bounded_preview_timeout(self):
        from unittest.mock import patch
        from bridge.web import load_text

        app = self.b.web_app
        owner_init = _make_init_data(self.bot_token, 999)
        url = f"{self.base}/directory/main/data"

        # Seed a persisted SQLite snapshot via a normal initial load
        async with self.http.post(url, json={"initData": owner_init, "progressive": True}) as r:
            self.assertEqual(r.status, 200)
            initial = await r.json()
        self.assertEqual(initial["counts"]["friends"], 5)

        saved_payload = json.loads(self.b.store.get("directory:v1"))
        self.assertEqual(len(saved_payload), 3)

        def _age_snapshot(age_seconds: float) -> None:
            aged = [saved_payload[0], time.time() - age_seconds, saved_payload[2]]
            self.b.store.set("directory:v1", json.dumps(aged, ensure_ascii=False, separators=(",", ":")))

        # 1) 6-day-old snapshot is reused as stale preview while slow refresh runs; 8-day-old expires
        _age_snapshot(6 * 24 * 3600)
        app._directory_cache = None
        app._directory_dirty = False
        app._directory_job = None
        app._directory_preview = None
        ready = asyncio.Event()
        orig_list_groups = self.b.wx.list_groups

        async def slow_groups(**kw):
            await ready.wait()
            return await orig_list_groups(**kw)

        self.b.wx.list_groups = slow_groups
        try:
            with patch("bridge.webapp.directory._DIRECTORY_FIRST_WAIT", 0.02):
                async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                    self.assertEqual(r.status, 200)
                    prev6 = await r.json()
            self.assertTrue(prev6.get("pending"))
            self.assertTrue(prev6.get("preview"))
            self.assertEqual(prev6["counts"]["friends"], 5)
            ready.set()
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": True}) as r:
                self.assertEqual(r.status, 200)
                done6 = await r.json()
            self.assertFalse(done6.get("pending"))
            self.assertFalse(done6.get("stale"))
        finally:
            self.b.wx.list_groups = orig_list_groups

        _age_snapshot(8 * 24 * 3600)
        self.assertIsNone(await app._load_directory_snapshot(app._directory_identity()))

        # 2) Fast 409 profile_unavailable (< 0.5s) falls back to the 2-day-old SQLite snapshot with stale=True
        _age_snapshot(2 * 24 * 3600)
        app._directory_cache = None
        app._directory_dirty = False
        app._directory_job = None
        app._directory_preview = None
        orig_handler = self.daemon.handler

        def make_error_handler(status: int, code: str):
            def _handler(request: httpx.Request) -> httpx.Response:
                if request.method == "GET" and request.url.path.endswith("/contacts"):
                    return httpx.Response(status, json={"error": {"code": code}})
                return orig_handler(request)
            return _handler

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(make_error_handler(409, "profile_unavailable")),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        try:
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                self.assertEqual(r.status, 200)
                fallback = await r.json()
            self.assertFalse(fallback.get("pending"))
            self.assertTrue(fallback.get("stale"))
            self.assertIn("微信资料暂时不可读", fallback.get("staleError") or "")
            self.assertEqual(fallback["counts"]["friends"], 5)
            self.assertIn(fallback["ticket"], fallback["friends"][0]["avatarUrl"])
            self.assertIsNone(app._directory_job)
            # Stale fallback must NOT poison RAM cache as fresh, while arming background prewarm backoff
            self.assertIsNone(app._directory_cache)
            self.assertGreater(app._directory_prewarm_failures, 0)

            # 3) Auth failure (401 auth_required) must NOT fall back to stale snapshot
            await self.b.wx.http.aclose()
            self.b.wx.http = httpx.AsyncClient(
                transport=httpx.MockTransport(make_error_handler(401, "auth_required")),
                base_url="http://mock/v1/",
                headers={"Authorization": "Bearer secret-token"},
            )
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                self.assertEqual(r.status, 502)
                auth_err = await r.json()
            self.assertIn("微信未登录", auth_err.get("error") or "")
        finally:
            await self.b.wx.http.aclose()
            self.b.wx.http = httpx.AsyncClient(
                transport=httpx.MockTransport(orig_handler),
                base_url="http://mock/v1/",
                headers={"Authorization": "Bearer secret-token"},
            )

        # Retry after daemon recovers hits daemon immediately (not blocked by stale RAM cache) and clears backoff
        self.daemon.contacts[FRIEND_L]["remark"] = "林复原"
        self.daemon.contacts[FRIEND_L]["displayName"] = "林复原"
        async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
            self.assertEqual(r.status, 200)
            recovered = await r.json()
        self.assertFalse(recovered.get("pending"))
        self.assertFalse(recovered.get("stale"))
        self.assertEqual(recovered["counts"]["friends"], 5)
        self.assertEqual({f["id"]: f["name"] for f in recovered["friends"]}[FRIEND_L], "林复原")
        self.assertEqual(app._directory_prewarm_failures, 0)

        # 4) Cold start with slow /contacts bounds preview fetch so poll=False returns pending=True promptly
        self.b.store.set("directory:v1", "")
        app.invalidate_all_caches()
        contacts_ready = asyncio.Event()
        orig_list_contacts = self.b.wx.list_contacts

        async def slow_contacts(**kw):
            await contacts_ready.wait()
            return await orig_list_contacts(**kw)

        self.b.wx.list_contacts = slow_contacts
        try:
            t0 = time.monotonic()
            with (
                patch("bridge.webapp.directory._DIRECTORY_FIRST_WAIT", 0.02),
                patch("bridge.webapp.directory._DIRECTORY_PREVIEW_WAIT", 0.05),
            ):
                async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": False}) as r:
                    self.assertEqual(r.status, 200)
                    pending_resp = await r.json()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0)
            self.assertTrue(pending_resp.get("pending"))
            self.assertNotIn("friends", pending_resp)

            contacts_ready.set()
            async with self.http.post(url, json={"initData": owner_init, "progressive": True, "poll": True}) as r:
                self.assertEqual(r.status, 200)
                completed = await r.json()
            self.assertFalse(completed.get("pending"))
            self.assertEqual(completed["counts"]["friends"], 5)
        finally:
            self.b.wx.list_contacts = orig_list_contacts

        # 5) Frontend HTML includes bounded timeout, abort-safe JSON parse, stale fallback & retry banner guards
        dir_html = load_text("directory.html")
        for needle in (
            "AbortController",
            "DIRECTORY_LOAD_TIMEOUT_MS",
            "DIRECTORY_REQUEST_TIMEOUT_MS",
            "pollingStarted",
            "ensurePartialBanner",
            "data.stale",
            "isTimeout",
            "通讯录响应格式异常，请重试",
        ):
            self.assertIn(needle, dir_html)
        self.assertNotIn("backdrop-filter", dir_html)

    async def test_directory_o1_dest_lookup_gzip_middleware_and_413_json_limit(self):
        from unittest.mock import patch

        app = self.b.web_app

        # 1) O(1) _build_dest_lookup matches Bridge._dest_for_thread across both groups & topics modes
        self.b.store.link(FRIEND_A, -10010, "Alice")
        self.b.store.link(OA_ID, -10011, "TechOA")
        self.b.store.link_topic(FRIEND_Z, -20001, 11, "ZengTopic")
        self.b.store.link_topic(OA_ID, -20002, 22, "OATopic")
        self.b.store.link_topic_group(FRIEND_L, -30001, "LinGroup")
        self.b.store.link_topic_group(FRIEND_C, -20001, "ForumZeroInvalid")

        sample_ids = [FRIEND_A, FRIEND_Z, FRIEND_L, FRIEND_C, OA_ID, "wxid_unlinked"]
        saved_topics = self.b.topics
        saved_forum = self.b.forum_chat
        saved_oa_forum = self.b.oa_forum_chat
        try:
            for topics_flag, fchat, oachat in (
                (False, None, None),
                (False, None, -20002),
                (True, -20001, None),
                (True, -20001, -20002),
            ):
                self.b.topics = topics_flag
                self.b.forum_chat = fchat
                self.b.oa_forum_chat = oachat
                fast_dest = app._build_dest_lookup()
                for cid in sample_ids:
                    self.assertEqual(
                        fast_dest(cid),
                        self.b._dest_for_thread(cid),
                        f"mismatch for {cid} under topics={topics_flag}, forum={fchat}, oa={oachat}",
                    )
        finally:
            self.b.topics = saved_topics
            self.b.forum_chat = saved_forum
            self.b.oa_forum_chat = saved_oa_forum

        # Materialization uses bulk lookup (zero per-row topic_for_thread / chat_for_thread SQLite queries)
        owner_init = _make_init_data(self.bot_token, 999)
        with (
            patch.object(self.b.store, "topic_for_thread", side_effect=AssertionError("N+1 topic query")),
            patch.object(self.b.store, "chat_for_thread", side_effect=AssertionError("N+1 chat query")),
        ):
            async with self.http.post(
                f"{self.base}/directory/main/data", json={"initData": owner_init},
            ) as r:
                self.assertEqual(r.status, 200)
                data = await r.json()
        by_id = {f["id"]: f for f in data["friends"]}
        self.assertTrue(by_id[FRIEND_A]["hasChat"])
        self.assertFalse(by_id[FRIEND_Z]["hasChat"])

        # 2) Gzip middleware compresses Mini App HTML shells & adds frame-ancestors CSP
        async with self.http.get(
            f"{self.base}/directory/main", headers={"Accept-Encoding": "gzip"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
            self.assertIn("Accept-Encoding", r.headers.get("Vary", ""))
            self.assertIn("frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;",
                          r.headers.get("Content-Security-Policy", ""))
            html_body = await r.text()
        self.assertIn("DIRECTORY_LOAD_TIMEOUT_MS", html_body)

        # 3) Oversized JSON payload (>64 KiB) returns clean HTTP 413 instead of false 403
        big_body = json.dumps({"initData": owner_init, "pad": "x" * (70 * 1024)}).encode("utf-8")
        async with self.http.post(
            f"{self.base}/directory/main/data",
            data=big_body,
            headers={"Content-Type": "application/json"},
        ) as r:
            self.assertEqual(r.status, 413)
            err = await r.json()
        self.assertIn("过大", err["error"])

    async def test_lazy_utf8_template_cache_bounded_and_all_shells_render(self):
        import subprocess
        import sys
        from bridge import web as web_assets

        # 1) Fresh import of bridge.webapp.server caches 0 HTML/JS templates at startup
        code = (
            "import bridge.webapp.server, bridge.web as w\n"
            "if hasattr(w.load_text, 'cache_info'):\n"
            "    raise SystemExit('load_text must not be permanently lru_cached')\n"
            "if len(w._WEB_BYTES_CACHE) != 0:\n"
            "    raise SystemExit(f'expected 0 cached templates, got {len(w._WEB_BYTES_CACHE)}')\n"
            "if w.web_cache_bytes() != 0:\n"
            "    raise SystemExit(f'expected 0 cached bytes, got {w.web_cache_bytes()}')\n"
        )
        res = subprocess.run([sys.executable, "-OO", "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

        # 2) Serving every Mini App shell + call page + worklet renders valid UTF-8 with CSP nonce & bounded byte cache
        web_assets.clear_web_cache()
        self.assertEqual(web_assets.web_cache_bytes(), 0)
        paths = (
            "/",
            "/worklet.js",
            "/history/12345678",
            "/moments/feed",
            "/favorites/all",
            f"/contact/{FRIEND_A}",
            f"/group/{ROOM_SAVED}",
            "/directory/main",
            "/red-packet/12345678",
            "/me/self",
        )
        for path in paths:
            async with self.http.get(f"{self.base}{path}") as r:
                self.assertEqual(r.status, 200, path)
                body = await r.text()
                self.assertTrue(body, path)
                if path == "/worklet.js":
                    self.assertIn("registerProcessor", body)
                else:
                    csp = r.headers.get("Content-Security-Policy", "")
                    self.assertIn("script-src 'nonce-", csp, path)
                    self.assertNotIn("__NONCE__", body, path)
                    self.assertNotIn("__CFG__", body, path)
                    self.assertNotIn("__WORKLET__", body, path)
            self.assertLessEqual(len(web_assets._WEB_BYTES_CACHE), web_assets._WEB_BYTES_CACHE_MAX_ITEMS)
            self.assertLessEqual(web_assets.web_cache_bytes(), web_assets._WEB_BYTES_CACHE_MAX_BYTES)

        self.assertGreater(web_assets.web_cache_bytes(), 0)
        web_assets.clear_web_cache()
        self.assertEqual(len(web_assets._WEB_BYTES_CACHE), 0)
        self.assertEqual(web_assets.web_cache_bytes(), 0)

    async def test_idle_cache_sweeper_evicts_caches_and_respects_active_calls_and_healthz(self):
        from unittest.mock import patch
        from bridge import web as web_assets
        from bridge.webapp import server as srv_mod

        app = self.b.web_app
        app._last_web_access_at = 0.0

        # /healthz must not refresh _last_web_access_at
        async with self.http.get(f"{self.base}/healthz") as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(app._last_web_access_at, 0.0)

        # Normal Mini App requests refresh _last_web_access_at
        async with self.http.get(f"{self.base}/directory/main") as r:
            self.assertEqual(r.status, 200)
        access_ts = app._last_web_access_at
        self.assertGreater(access_ts, 0.0)
        self.assertGreater(web_assets.web_cache_bytes(), 0)

        # Populate hot + expired entries across WebApp caches
        app._moments_media_cache[("p1", 0, "full")] = (b"m" * 1024, "image/jpeg", '"e1"', access_ts + 1800.0)
        app._moments_media_cache_bytes = 1024
        app._fav_media_cache[(1, "d1", "full")] = (b"f" * 2048, "image/png", "a.png", access_ts)
        app._fav_media_cache_bytes = 2048
        app._history_sticker_cache["s_live"] = (b"s" * 512, "image/gif", access_ts + 600.0)
        app._history_sticker_cache["s_old"] = (b"x" * 256, "image/gif", access_ts - 1.0)
        app._history_sticker_cache_bytes = 768
        app._fav_note_html_cache[(1, 1)] = {"html": "<p>ok</p>"}
        app._fav_note_full_text[1] = (1, "note")
        app._fav_preview_cache[(1, 1)] = {"title": "preview"}
        app._avatar_cache["wxid_live"] = (b"a" * 64, "image/jpeg", access_ts + 600.0)
        app._avatar_cache["wxid_old"] = (b"b" * 64, "image/jpeg", access_ts - 1.0)
        app._avatar_cache_bytes = 128
        app._own_avatar_cache = ("acc:self", "1", b"o" * 512, "image/jpeg", access_ts + 3600.0)
        app._own_cover_cache = ("acc:self", "1", b"c" * 4096, "image/jpeg", access_ts + 3600.0)
        app._directory_preview = {"friends": [{"id": "wxid_1"}]}
        app._labels_cache = (([{"id": 1, "name": "vip"}], False, ""), access_ts)
        app.article_cache.put("https://www.xiaohongshu.com/explore/1", srv_mod.articles.Article(url="u", title="t"))
        app._avatar_missing["wxid_miss_old"] = access_ts - 1.0
        app._contact_cache["wxid_c_old"] = ({"id": "wxid_c_old"}, access_ts - 400.0)
        app._contact_cache["wxid_c_fresh"] = ({"id": "wxid_c_fresh"}, access_ts)
        app._group_cache["g_old@chatroom"] = (({}, [], False), access_ts - 400.0)
        app._group_cache["g_fresh@chatroom"] = (({}, [], False), access_ts)
        app._group_meta_cache["gm_old@chatroom"] = ({"isInGroup": True}, "1", access_ts - 4000.0)
        app._group_meta_cache["gm_fresh@chatroom"] = ({"isInGroup": True}, "1", access_ts)
        draft_old = app.create_moments_share_draft(
            url="https://example.com/old", title="old", cover_bytes=b"\xff\xd8\xff\xe0" + b"1" * 100,
        )
        draft_fresh = app.create_moments_share_draft(
            url="https://example.com/new", title="new", cover_bytes=b"\xff\xd8\xff\xe0" + b"2" * 100,
        )
        app._moments_share_drafts[draft_old]["createdAt"] = access_ts - 2000.0
        app._moments_share_drafts[draft_fresh]["createdAt"] = access_ts

        class FakeSession:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        fake_sess = FakeSession()
        app.article_fetcher._session = fake_sess
        app.article_fetcher._last_used = access_ts
        app.article_fetcher._active_requests = 0

        # 1) While active (just accessed), only expired TTL entries & expired drafts are evicted
        with patch.object(srv_mod, "schedule_trim_memory") as trim_mock:
            evicted = await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 10.0)
        self.assertTrue(evicted)
        self.assertNotIn("s_old", app._history_sticker_cache)
        self.assertIn("s_live", app._history_sticker_cache)
        self.assertEqual(app._history_sticker_cache_bytes, 512)
        self.assertNotIn("wxid_old", app._avatar_cache)
        self.assertIn("wxid_live", app._avatar_cache)
        self.assertNotIn("wxid_miss_old", app._avatar_missing)
        self.assertNotIn("wxid_c_old", app._contact_cache)
        self.assertNotIn("g_old@chatroom", app._group_cache)
        self.assertNotIn("gm_old@chatroom", app._group_meta_cache)
        self.assertNotIn(draft_old, app._moments_share_drafts)
        self.assertIn(draft_fresh, app._moments_share_drafts)
        self.assertEqual(app._moments_share_draft_bytes, 104)
        self.assertIn(("p1", 0, "full"), app._moments_media_cache)
        self.assertFalse(fake_sess.closed)
        self.assertGreater(web_assets.web_cache_bytes(), 0)
        trim_mock.assert_called_once()

        # 2) Active call session blocks idle cache wipe even past idle_seconds
        app.sessions["active-call"] = object()  # type: ignore[assignment]
        try:
            with patch.object(srv_mod, "schedule_trim_memory"):
                await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
            self.assertIn(("p1", 0, "full"), app._moments_media_cache)
            self.assertFalse(fake_sess.closed)
            self.assertGreater(web_assets.web_cache_bytes(), 0)
        finally:
            app.sessions.pop("active-call", None)

        # 3) Once idle with no active calls, all heavy caches + web template bytes + idle fetcher + shrink_memory run
        shrink_calls: list[int] = []
        with (
            patch.object(srv_mod, "schedule_trim_memory") as trim_idle,
            patch.object(self.b.store, "shrink_memory", create=True, side_effect=lambda: shrink_calls.append(1)),
        ):
            evicted_idle = await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
        self.assertTrue(evicted_idle)
        self.assertEqual(len(app._moments_media_cache), 0)
        self.assertEqual(app._moments_media_cache_bytes, 0)
        self.assertEqual(len(app._fav_media_cache), 0)
        self.assertEqual(app._fav_media_cache_bytes, 0)
        self.assertEqual(len(app._history_sticker_cache), 0)
        self.assertEqual(app._history_sticker_cache_bytes, 0)
        self.assertEqual(len(app._fav_note_html_cache), 0)
        self.assertEqual(len(app._fav_note_full_text), 0)
        self.assertEqual(len(app._fav_preview_cache), 0)
        self.assertEqual(len(app._avatar_cache), 0)
        self.assertEqual(app._avatar_cache_bytes, 0)
        self.assertIsNone(app._own_avatar_cache)
        self.assertIsNone(app._own_cover_cache)
        self.assertIsNone(app._directory_preview)
        self.assertIsNone(app._labels_cache)
        self.assertEqual(len(app._contact_cache), 0)
        self.assertEqual(len(app._group_cache), 0)
        self.assertEqual(len(app._group_meta_cache), 0)
        self.assertIsNone(app.article_cache.get("https://www.xiaohongshu.com/explore/1"))
        self.assertEqual(web_assets.web_cache_bytes(), 0)
        self.assertTrue(fake_sess.closed)
        self.assertIsNone(app.article_fetcher._session)
        self.assertEqual(shrink_calls, [1])
        trim_idle.assert_called_once()

        # 4) _avatar_cache enforces a byte budget in addition to item count
        with patch("bridge.webapp.media._AVATAR_CACHE_MAX_BYTES", 1024), \
             patch("bridge.webapp.media._AVATAR_CACHE_ITEM_MAX_BYTES", 600):
            app._remember_avatar("u1", (b"1" * 500, "image/jpeg"), 600.0)
            app._remember_avatar("u2", (b"2" * 500, "image/jpeg"), 600.0)
            app._remember_avatar("u3", (b"3" * 500, "image/jpeg"), 600.0)
            app._remember_avatar("u_huge", (b"x" * 700, "image/jpeg"), 600.0)
            self.assertNotIn("u1", app._avatar_cache)
            self.assertIn("u2", app._avatar_cache)
            self.assertIn("u3", app._avatar_cache)
            self.assertNotIn("u_huge", app._avatar_cache)
            self.assertEqual(app._avatar_cache_bytes, 1000)

    async def test_directory_frame_csp_and_contact_embedded_shell_flag(self):
        from bridge.webapp.auth import make_contact_sig, make_directory_sig

        # 1) Directory shells permit same-origin frames
        dir_sig = make_directory_sig("main", self.bot_token)
        for path in (
            f"{self.base}/?tgWebAppStartParam=d_main",
            f"{self.base}/directory/main?sig={dir_sig}",
        ):
            async with self.http.get(path) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("frame-src 'self';", r.headers.get("Content-Security-Policy", ""))

        # 2) Contact shells never permit framing other pages and only set embedded=true when ?embedded=1
        eid = f"u_{FRIEND_A}"
        csig = make_contact_sig(eid, self.bot_token)
        for path, want_embedded in (
            (f"{self.base}/?tgWebAppStartParam=c_{eid}", False),
            (f"{self.base}/?tgWebAppStartParam=c_{eid}&embedded=1", True),
            (f"{self.base}/contact/{eid}?sig={csig}", False),
            (f"{self.base}/contact/{eid}?sig={csig}&embedded=1", True),
            (f"{self.base}/contact/{eid}?sig={csig}&embedded=0", False),
        ):
            async with self.http.get(path) as r:
                self.assertEqual(r.status, 200)
                csp = r.headers.get("Content-Security-Policy", "")
                self.assertNotIn("frame-src", csp)
                body = await r.text()
                expected = '"embedded": true' if want_embedded else '"embedded": false'
                self.assertIn(expected, body)

    def test_embedded_contact_profile_relay_lifecycle_in_node(self):
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        dir_html = load_text("directory.html")
        contact_html = load_text("contact.html")
        dir_scripts = re.findall(r"<script\b[^>]*>([\s\S]*?)</script>", dir_html)
        contact_scripts = re.findall(r"<script\b[^>]*>([\s\S]*?)</script>", contact_html)
        self.assertGreaterEqual(len(dir_scripts), 1)
        self.assertGreaterEqual(len(contact_scripts), 1)

        dir_js = dir_scripts[-1].replace(
            "__CFG__",
            json.dumps({"base": "/wxcall", "eid": "main", "sig": "", "initialTab": "main"}),
        )
        contact_js = contact_scripts[-1].replace(
            "__CFG__",
            json.dumps({"base": "/wxcall", "eid": "u_wxid_anna", "sig": "", "initialTab": "", "embedded": True}),
        )

        harness = r"""
const assert = require('assert');
const vm = require('vm');

function makeClassList() {
  const s = new Set();
  return {
    add(...xs) { xs.forEach(x => s.add(x)); },
    remove(...xs) { xs.forEach(x => s.delete(x)); },
    toggle(x, f) { if (f === undefined) { if (s.has(x)) s.delete(x); else s.add(x); } else if (f) s.add(x); else s.delete(x); },
    contains(x) { return s.has(x); },
  };
}

function makeEl(tag, id) {
  const listeners = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: id || '',
    className: '',
    hidden: false,
    disabled: false,
    value: '',
    type: '',
    title: '',
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    classList: makeClassList(),
    _text: '',
    _src: '',
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v == null ? '' : v); if (this._text === '') this.children = []; },
    set innerHTML(v) { this._innerHTML = String(v == null ? '' : v); },
    get innerHTML() { return this._innerHTML || ''; },
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const i = this.parentNode.children.indexOf(this);
      return i >= 0 ? (this.parentNode.children[i + 1] || null) : null;
    },
    get src() { return this._src; },
    set src(v) {
      this._src = String(v);
      if (this.tagName === 'IFRAME' && this.parentNode) {
        this._srcMutationsWhileAttached = (this._srcMutationsWhileAttached || 0) + 1;
      }
    },
    appendChild(ch) {
      if (!ch) return ch;
      if (ch.isFragment) {
        ch.children.forEach(c => this.appendChild(c));
        ch.children = [];
        return ch;
      }
      ch.parentNode = this;
      this.children.push(ch);
      if (ch.tagName === 'IFRAME' && !ch.contentWindow) {
        const frameMsgs = [];
        ch._received = frameMsgs;
        ch.contentWindow = {
          postMessage(data, origin) { frameMsgs.push({data, origin}); },
        };
      }
      return ch;
    },
    insertBefore(ch, ref) {
      if (!ref) return this.appendChild(ch);
      const idx = this.children.indexOf(ref);
      ch.parentNode = this;
      if (idx >= 0) this.children.splice(idx, 0, ch);
      else this.children.push(ch);
      return ch;
    },
    removeChild(ch) {
      const idx = this.children.indexOf(ch);
      if (idx >= 0) this.children.splice(idx, 1);
      ch.parentNode = null;
      return ch;
    },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    setAttribute(k, v) { this['attr_' + k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this, 'attr_' + k) ? this['attr_' + k] : null; },
    removeAttribute(k) { delete this['attr_' + k]; },
    contains(node) {
      let cur = node;
      while (cur) { if (cur === this) return true; cur = cur.parentNode; }
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSel(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      listeners[type] = (listeners[type] || []).filter(f => f !== fn);
    },
    dispatchEvent(type, ev) {
      const eventObj = Object.assign({target: this, preventDefault() {}, stopPropagation() {}}, ev || {});
      let cur = this;
      while (cur) {
        (cur._listeners[type] || []).slice().forEach(fn => fn(eventObj));
        cur = cur.parentNode;
      }
    },
    _listeners: listeners,
    querySelector(sel) { return findOne(this, sel); },
    querySelectorAll(sel) { return findAll(this, sel); },
    getBoundingClientRect() { return {top: 0, left: 0, width: 390, height: 844, bottom: 844, right: 390}; },
    focus() {},
    select() {},
    scrollIntoView() {},
  };
  return el;
}

function matchesSel(el, sel) {
  if (!el || !sel) return false;
  if (sel.startsWith('[') && sel.endsWith(']')) return el.getAttribute && el.getAttribute(sel.slice(1, -1)) !== null;
  if (sel.startsWith('.')) return (' ' + (el.className || '') + ' ').includes(' ' + sel.slice(1) + ' ');
  if (sel.startsWith('#')) return el.id === sel.slice(1);
  return el.tagName === sel.toUpperCase();
}
function findAll(root, sel, out = []) {
  for (const ch of (root.children || [])) {
    if (matchesSel(ch, sel)) out.push(ch);
    findAll(ch, sel, out);
  }
  return out;
}
function findOne(root, sel) {
  const all = findAll(root, sel);
  return all[0] || null;
}

function makeStorage() {
  const m = new Map();
  return {
    get length() { return m.size; },
    key(i) { return Array.from(m.keys())[i] || null; },
    getItem(k) { return m.has(k) ? m.get(k) : null; },
    setItem(k, v) { m.set(String(k), String(v)); },
    removeItem(k) { m.delete(String(k)); },
    _dump() { return Object.fromEntries(m.entries()); },
  };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i++) {
    await new Promise(r => setImmediate(r));
  }
}

async function runDirectoryScenario(dirJs) {
  const tgPosted = [];
  const winListeners = {};
  const docListeners = {};
  const storage = makeStorage();
  const byId = {};
  const body = makeEl('body');
  ['viewStage', 'edgeBackPill', 'main', 'azRail', 'azHud', 'modalMask', 'modalSheet', 'toast'].forEach(id => {
    const el = makeEl('div', id);
    if (id === 'modalMask' || id === 'toast' || id === 'azRail' || id === 'azHud') el.hidden = true;
    byId[id] = el;
    body.appendChild(el);
  });

  const apiCalls = [];
  let scrolledY = 420;
  let navigatedHref = null;
  let pollResolve = null;
  let getCount = 0;
  const fakeParent = {
    postMessage(raw) { tgPosted.push(typeof raw === 'string' ? JSON.parse(raw) : raw); },
  };

  const doc = {
    documentElement: makeEl('html'),
    body,
    getElementById(id) { return byId[id] || findOne(body, '#' + id); },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t), children: []}; },
    createDocumentFragment() { return {isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    querySelector(sel) { return findOne(body, sel); },
  };

  const loc = {
    origin: 'https://example.com',
    _href: 'https://example.com/wxcall/?tgWebAppStartParam=d_main#tgWebAppData=fake&tgWebAppVersion=7.0',
    get href() { return this._href; },
    set href(v) { navigatedHref = String(v); this._href = String(v); },
    hash: '#tgWebAppData=fake&tgWebAppVersion=7.0',
    search: '?tgWebAppStartParam=d_main',
    replace(v) { navigatedHref = String(v); this._href = String(v); },
  };

  const ctx = {
    console,
    URL,
    URLSearchParams,
    Date,
    Math,
    JSON,
    Promise,
    Set,
    Map,
    Array,
    Object,
    RegExp,
    Error,
    Number,
    String,
    Boolean,
    parseInt,
    parseFloat,
    decodeURIComponent,
    encodeURIComponent,
    setTimeout(fn, ms) {
      if (ms === 500) { pollResolve = fn; return 2; }
      return 1;
    },
    clearTimeout() {},
    requestAnimationFrame(fn) { fn(); return 1; },
    cancelAnimationFrame() {},
    IntersectionObserver: undefined,
    document: doc,
    location: loc,
    sessionStorage: storage,
    history: {length: 1, back() {}},
    innerWidth: 390,
    innerHeight: 844,
    get scrollY() { return scrolledY; },
    scrollTo(x, y) { scrolledY = y; },
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null},
    parent: fakeParent,
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    fetch: async (url, opts) => {
      const bodyObj = JSON.parse((opts && opts.body) || '{}');
      apiCalls.push(bodyObj);
      if (bodyObj.action === 'get') {
        getCount += 1;
        if (getCount === 1) {
          return {
            ok: true,
            status: 200,
            json: async () => ({
              ticket: 't1',
              pending: true,
              stale: false,
              friends: [{id: 'wxid_anna', name: '安娜', remark: '安娜', letter: 'A', labels: []}],
              groups: [],
              labels: [],
              officialAccounts: [],
              wecom: [],
              blocked: [],
              counts: {friends: 1, starred: 0, blocked: 0, pendingRequests: 0, chatsOnly: 0, groups: 0, savedGroups: 0, foldedGroups: 0, labels: 0, oa: 0, wecom: 0},
            }),
          };
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ticket: 't1',
            pending: false,
            stale: false,
            friends: [
              {id: 'wxid_anna', name: '安娜', remark: '安娜', letter: 'A', labels: []},
              {id: 'wxid_linmei', name: '林梅', remark: '林梅', letter: 'L', labels: []},
            ],
            groups: [],
            labels: [],
            officialAccounts: [],
            wecom: [],
            blocked: [],
            counts: {friends: 2, starred: 0, blocked: 0, pendingRequests: 0, chatsOnly: 0, groups: 0, savedGroups: 0, foldedGroups: 0, labels: 0, oa: 0, wecom: 0},
          }),
        };
      }
      if (bodyObj.action === 'open_contact') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ticket: 't1',
            pageUrl: '/wxcall/?tgWebAppStartParam=c_u_wxid_anna&back=1',
          }),
        };
      }
      throw new Error('Unexpected fetch action: ' + bodyObj.action);
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(dirJs, ctx);
  await flushMicrotasks();

  // Click the friend row for 安娜 to open contact profile in place while background sync is still polling
  const rows = findAll(byId.main, '[data-open-uid]');
  assert(rows.length >= 1, 'Expected at least 1 rendered contact row');
  rows[0].dispatchEvent('click');
  await flushMicrotasks();

  const layer = findOne(body, '.contact-profile-layer');
  assert(layer, 'Expected .contact-profile-layer');
  assert.strictEqual(layer.hidden, false, 'Expected contact profile layer to be mounted');
  assert.strictEqual(layer.classList.contains('pending'), true, 'Expected contact profile layer to stay pending until iframe is ready (no white about:blank flash)');
  const frame = findOne(layer, 'iframe');
  assert(frame, 'Expected iframe inside .contact-profile-layer');
  assert(frame.src.includes('embedded=1'), 'Expected embedded=1 in iframe src: ' + frame.src);
  assert(body.classList.contains('modal-open'), 'Expected body.modal-open lock while profile overlay is open');
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_ready'}),
  }));
  assert.strictEqual(layer.classList.contains('pending'), false, 'Expected contact_profile_ready to reveal contact overlay');
  frame.dispatchEvent('load');

  // 0) Background directory poll finishing while overlay is open must NOT hide Telegram Back button
  assert(typeof pollResolve === 'function', 'Expected background directory poll timer');
  tgPosted.length = 0;
  const runPoll = pollResolve;
  pollResolve = null;
  runPoll();
  await flushMicrotasks();
  assert(
    !tgPosted.some(e => e.eventType === 'web_app_setup_back_button' && e.eventData && e.eventData.is_visible === false),
    'Background directory render while overlay is open must not hide TG back button: ' + JSON.stringify(tgPosted),
  );
  const getCallsBeforeOpen = apiCalls.filter(c => c.action === 'get').length;

  // 1) Relay web_app_open_tg_link from embedded contact iframe to TG parent
  tgPosted.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'web_app_open_tg_link', eventData: {path_full: '/c/123'}}),
  }));
  assert(
    tgPosted.some(e => e.eventType === 'web_app_open_tg_link' && e.eventData && e.eventData.path_full === '/c/123'),
    'Expected directory to relay web_app_open_tg_link from iframe, got: ' + JSON.stringify(tgPosted),
  );

  // 2) Cross-origin iframe message must be ignored
  tgPosted.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://evil.example',
    data: JSON.stringify({eventType: 'web_app_open_tg_link', eventData: {path_full: '/evil'}}),
  }));
  assert.strictEqual(tgPosted.length, 0, 'Cross-origin message must not be relayed');

  // 3) TG back button forwards back_button_pressed into iframe, then contact_profile_close closes cleanly
  (winListeners.message || []).forEach(fn => fn({
    source: fakeParent,
    origin: 'https://web.telegram.org',
    data: JSON.stringify({eventType: 'back_button_pressed'}),
  }));
  assert(
    frame._received.some(m => JSON.parse(m.data).eventType === 'back_button_pressed'),
    'Expected back_button_pressed forwarded to contact iframe',
  );

  tgPosted.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_close'}),
  }));
  await flushMicrotasks();

  assert.strictEqual(layer.hidden, true, 'Expected contact_profile_close to hide overlay');
  assert.strictEqual(body.classList.contains('modal-open'), false, 'Expected modal-open cleared on close');
  assert.strictEqual(findOne(layer, 'iframe'), null, 'Expected iframe removed on close instead of about:blank history push');
  assert.strictEqual(frame._srcMutationsWhileAttached || 0, 0, 'Expected no src mutation on attached iframe');
  assert.strictEqual(scrolledY, 420, 'Expected scroll position preserved');
  assert(
    tgPosted.some(e => e.eventType === 'web_app_setup_back_button' && e.eventData && e.eventData.is_visible === false),
    'Expected TG back button hidden after returning to main view',
  );
  assert.strictEqual(
    apiCalls.filter(c => c.action === 'get').length,
    getCallsBeforeOpen,
    'Clean close without mutations should not reload directory',
  );

  // 4) Dirty close triggers silent refresh and clears cached directory
  const rows2 = findAll(byId.main, '[data-open-uid]');
  rows2[0].dispatchEvent('click');
  await flushMicrotasks();
  const frame2 = findOne(layer, 'iframe');
  assert(frame2, 'Expected fresh iframe on second open');
  frame2.dispatchEvent('load');

  storage.setItem('wxDirCache:main', JSON.stringify({ts: Date.now(), data: {friends: []}}));
  (winListeners.message || []).forEach(fn => fn({
    source: frame2.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_dirty'}),
  }));
  assert.strictEqual(storage.getItem('wxDirCache:main'), null, 'Expected dirty event to drop cached dir');

  (winListeners.message || []).forEach(fn => fn({
    source: frame2.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_close'}),
  }));
  await flushMicrotasks();
  assert.strictEqual(
    apiCalls.filter(c => c.action === 'get').length,
    getCallsBeforeOpen + 1,
    'Dirty close must silently refresh directory',
  );

  // 5) contact_profile_navigate performs top-level navigation only for same-origin URLs,
  //    keeps the profile overlay mounted while navigating (no directory flash), and cleans up on bfcache pageshow
  scrolledY = 420;
  const rows3 = findAll(byId.main, '[data-open-uid]');
  rows3[0].dispatchEvent('click');
  await flushMicrotasks();
  const frame3 = findOne(layer, 'iframe');
  frame3.dispatchEvent('load');
  navigatedHref = null;
  (winListeners.message || []).forEach(fn => fn({
    source: frame3.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_navigate', eventData: {url: 'https://evil.example/x', keepBack: true}}),
  }));
  assert.strictEqual(navigatedHref, null, 'Cross-origin navigation request must be ignored');

  // 5a) Moments navigation (keepBack: true) must NOT hide/destroy contact overlay before navigation completes
  //     and must save contactUrl + pre-overlay scrollY so returning restores the contact profile
  scrolledY = 0; // simulate browser altering scrollY while body.modal-open locks scroll
  storage.removeItem('wxMiniAppBackStack');
  storage.removeItem('wxDirReturnState:main');
  (winListeners.message || []).forEach(fn => fn({
    source: frame3.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_navigate', eventData: {url: '/wxcall/?tgWebAppStartParam=m_a_wxid_anna&back=1', keepBack: true}}),
  }));
  assert(
    navigatedHref && navigatedHref.startsWith('https://example.com/wxcall/?tgWebAppStartParam=m_a_wxid_anna&back=1#tgWebAppData=fake'),
    'Expected top-level navigation for Moments page, got: ' + navigatedHref,
  );
  assert.strictEqual(layer.hidden, false, 'Expected profile overlay to stay visible during top-level navigation (no directory flash)');
  assert.strictEqual(findOne(layer, 'iframe'), frame3, 'Expected profile iframe to stay mounted during top-level navigation');
  assert.strictEqual(body.classList.contains('modal-open'), true, 'Expected body.modal-open to remain set during top-level navigation');
  const savedRet = JSON.parse(storage.getItem('wxDirReturnState:main') || 'null');
  assert(savedRet && savedRet.scrollY === 420, 'Expected saved return state to preserve pre-overlay scrollY=420, got: ' + JSON.stringify(savedRet));
  assert(
    savedRet && typeof savedRet.contactUrl === 'string' && savedRet.contactUrl.includes('tgWebAppStartParam=c_u_wxid_anna'),
    'Expected saved return state to include contactUrl for Moments back navigation, got: ' + JSON.stringify(savedRet),
  );
  const savedRetRawForReload = storage.getItem('wxDirReturnState:main');
  const backStack1 = JSON.parse(storage.getItem('wxMiniAppBackStack') || '[]');
  assert.strictEqual(backStack1.length, 1, 'Expected one cross-page back entry pushed');

  // Duplicate navigate message while navigation is already in flight must be ignored
  navigatedHref = null;
  (winListeners.message || []).forEach(fn => fn({
    source: frame3.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_navigate', eventData: {url: '/wxcall/?tgWebAppStartParam=m_a_wxid_anna&back=1', keepBack: true}}),
  }));
  assert.strictEqual(navigatedHref, null, 'Duplicate contact_profile_navigate while navigating must be ignored');
  assert.strictEqual(JSON.parse(storage.getItem('wxMiniAppBackStack') || '[]').length, 1, 'Duplicate navigate must not push twice to back stack');

  // 5b) Returning from Moments via bfcache (pageshow persisted=true) MUST remount a fresh contact profile
  //     iframe (iOS WKWebView bfcache drops/freezes nested position:fixed iframes) over .restoring,
  //     re-enable TG back button, and close back to directory at scrollY=420 when Back is pressed
  loc._href = 'https://example.com/wxcall/?tgWebAppStartParam=d_main#tgWebAppData=fake&tgWebAppVersion=7.0';
  tgPosted.length = 0;
  (winListeners.pageshow || []).forEach(fn => fn({persisted: true}));
  await flushMicrotasks();
  assert.strictEqual(layer.hidden, false, 'Expected bfcache return from Moments to keep contact profile overlay open');
  const frame3Remount = findOne(layer, 'iframe');
  assert(frame3Remount && frame3Remount !== frame3, 'Expected bfcache return from Moments to remount a fresh contact iframe instead of reusing frozen bfcache frame');
  assert.strictEqual(layer.classList.contains('restoring'), true, 'Expected .restoring while remounting bfcache contact iframe');
  assert.strictEqual(layer.classList.contains('pending'), true, 'Expected .pending until remounted iframe signals ready');
  assert(frame3Remount.src.includes('tgWebAppStartParam=c_u_wxid_anna') && frame3Remount.src.includes('embedded=1'), 'Expected remounted iframe src to match Anna contact profile: ' + frame3Remount.src);
  assert.strictEqual(body.classList.contains('modal-open'), true, 'Expected bfcache return from Moments to keep body scroll locked');
  assert.strictEqual(storage.getItem('wxDirReturnState:main'), null, 'Expected bfcache pageshow to clear consumed return state');
  assert(
    tgPosted.some(e => e.eventType === 'web_app_setup_back_button' && e.eventData && e.eventData.is_visible === true),
    'Expected bfcache return from Moments to re-show TG back button: ' + JSON.stringify(tgPosted),
  );
  (winListeners.message || []).forEach(fn => fn({
    source: frame3Remount.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_ready'}),
  }));
  assert.strictEqual(layer.classList.contains('pending'), false, 'Expected remounted iframe to reveal on contact_profile_ready');
  assert.strictEqual(layer.classList.contains('restoring'), false, 'Expected .restoring cleared on contact_profile_ready');

  // Subsequent Back from contact profile closes overlay and returns to directory at scrollY=420
  tgPosted.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: frame3Remount.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_close'}),
  }));
  await flushMicrotasks();
  assert.strictEqual(layer.hidden, true, 'Expected closing contact profile after Moments return to hide overlay');
  assert.strictEqual(findOne(layer, 'iframe'), null, 'Expected closing contact profile to remove iframe');
  assert.strictEqual(body.classList.contains('modal-open'), false, 'Expected closing contact profile to unlock body scroll');
  assert.strictEqual(scrolledY, 420, 'Expected closing contact profile to restore directory scroll position');

  // 5c) Returning from Moments via full page reload (non-bfcache, e.g. Cache-Control: no-store)
  //     MUST immediately restore the contact profile overlay on boot with .restoring (no directory flash)
  await runDirectoryReloadRestoreScenario(dirJs, savedRetRawForReload);

  // 5d) Call navigation (keepBack: false) keeps overlay mounted while navigating, hides TG back button,
  //     does not save contactUrl in return state, and closes overlay if bfcache returns
  const rows4 = findAll(byId.main, '[data-open-uid]');
  rows4[0].dispatchEvent('click');
  await flushMicrotasks();
  const frame4 = findOne(layer, 'iframe');
  frame4.dispatchEvent('load');
  navigatedHref = null;
  tgPosted.length = 0;
  storage.removeItem('wxDirReturnState:main');
  (winListeners.message || []).forEach(fn => fn({
    source: frame4.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_navigate', eventData: {url: '/wxcall/call/tok123?h=abc', keepBack: false}}),
  }));
  assert(
    navigatedHref && navigatedHref.startsWith('https://example.com/wxcall/call/tok123?h=abc'),
    'Expected top-level navigation for call page, got: ' + navigatedHref,
  );
  assert.strictEqual(layer.hidden, false, 'Expected profile overlay to stay visible during call navigation');
  assert.strictEqual(findOne(layer, 'iframe'), frame4, 'Expected profile iframe to stay mounted during call navigation');
  assert.strictEqual(storage.getItem('wxDirReturnState:main'), null, 'Call navigation (keepBack=false) must not save contact return state');
  assert(
    tgPosted.some(e => e.eventType === 'web_app_setup_back_button' && e.eventData && e.eventData.is_visible === false),
    'Expected TG back button hidden on keepBack=false navigation',
  );
  (winListeners.pageshow || []).forEach(fn => fn({persisted: true}));
  await flushMicrotasks();
  assert.strictEqual(layer.hidden, true, 'Expected bfcache return from keepBack=false navigation to close contact overlay');
  assert.strictEqual(findOne(layer, 'iframe'), null, 'Expected bfcache return from keepBack=false navigation to remove iframe');
}

async function runDirectoryReloadRestoreScenario(dirJs, savedRetRaw) {
  const tgPosted = [];
  const winListeners = {};
  const docListeners = {};
  const storage = makeStorage();
  storage.setItem('wxDirReturnState:main', savedRetRaw);
  const byId = {};
  const body = makeEl('body');
  ['viewStage', 'edgeBackPill', 'main', 'azRail', 'azHud', 'modalMask', 'modalSheet', 'toast'].forEach(id => {
    const el = makeEl('div', id);
    if (id === 'modalMask' || id === 'azRail' || id === 'azHud' || id === 'toast') el.hidden = true;
    byId[id] = el;
    body.appendChild(el);
  });

  let scrolledY = 0;
  let navigatedHref = null;
  const fakeParent = {
    postMessage(raw) {
      try { tgPosted.push(JSON.parse(raw)); } catch (e) {}
    },
  };
  const doc = {
    documentElement: makeEl('html'),
    body,
    hidden: false,
    getElementById(id) { return byId[id] || findOne(body, '#' + id); },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t), children: []}; },
    createDocumentFragment() { return {isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    querySelector(sel) { return findOne(body, sel); },
  };
  const loc = {
    origin: 'https://example.com',
    _href: 'https://example.com/wxcall/?tgWebAppStartParam=d_main#tgWebAppData=fake&tgWebAppVersion=7.0',
    get href() { return this._href; },
    set href(v) { navigatedHref = String(v); this._href = String(v); },
    hash: '#tgWebAppData=fake&tgWebAppVersion=7.0',
    search: '?tgWebAppStartParam=d_main',
    replace(v) { navigatedHref = String(v); this._href = String(v); },
  };

  const ctx = {
    console,
    URL,
    URLSearchParams,
    Date,
    Math,
    JSON,
    Promise,
    Set,
    Map,
    Array,
    Object,
    RegExp,
    Error,
    Number,
    String,
    Boolean,
    parseInt,
    parseFloat,
    decodeURIComponent,
    encodeURIComponent,
    setTimeout(fn) { return 1; },
    clearTimeout() {},
    document: doc,
    location: loc,
    sessionStorage: storage,
    history: {length: 2, back() {}},
    innerWidth: 390,
    innerHeight: 844,
    get scrollY() { return scrolledY; },
    scrollTo(x, y) { scrolledY = y; },
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null},
    parent: fakeParent,
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    fetch: async (url, opts) => {
      const bodyObj = JSON.parse((opts && opts.body) || '{}');
      if (bodyObj.action === 'get') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ticket: 't2',
            pending: false,
            stale: false,
            friends: [
              {id: 'wxid_anna', name: '安娜', remark: '安娜', letter: 'A', labels: []},
              {id: 'wxid_linmei', name: '林梅', remark: '林梅', letter: 'L', labels: []},
            ],
            groups: [],
            labels: [],
            officialAccounts: [],
            wecom: [],
            blocked: [],
            counts: {friends: 2, starred: 0, blocked: 0, pendingRequests: 0, chatsOnly: 0, groups: 0, savedGroups: 0, foldedGroups: 0, labels: 0, oa: 0, wecom: 0},
          }),
        };
      }
      throw new Error('Unexpected fetch action on reload restore: ' + bodyObj.action);
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(dirJs, ctx);
  await flushMicrotasks();

  // Back button must boot as visible=true without blinking visible=false first
  const backEvents = tgPosted.filter(e => e.eventType === 'web_app_setup_back_button');
  assert(
    backEvents.length >= 1 && backEvents.every(e => e.eventData && e.eventData.is_visible === true),
    'Expected TG back button to stay visible=true during contact profile restore boot, got: ' + JSON.stringify(backEvents),
  );

  // Contact profile overlay must be immediately restored with .restoring + .pending before iframe paints
  const layer = findOne(body, '.contact-profile-layer');
  assert(layer, 'Expected .contact-profile-layer restored on reload');
  assert.strictEqual(layer.hidden, false, 'Expected restored contact profile layer to be visible');
  assert.strictEqual(layer.classList.contains('restoring'), true, 'Expected .restoring class on reload restore to prevent directory flash');
  assert.strictEqual(layer.classList.contains('pending'), true, 'Expected .pending class until restored iframe signals ready');
  assert.strictEqual(body.classList.contains('modal-open'), true, 'Expected body.modal-open locked during restored contact profile');
  assert.strictEqual(storage.getItem('wxDirReturnState:main'), null, 'Expected return state consumed on reload');

  const frame = findOne(layer, 'iframe');
  assert(frame, 'Expected restored contact iframe');
  assert(frame.src.includes('tgWebAppStartParam=c_u_wxid_anna'), 'Expected restored iframe src to point to Anna, got: ' + frame.src);
  assert(frame.src.includes('embedded=1'), 'Expected embedded=1 on restored iframe src: ' + frame.src);
  assert(frame.src.includes('#tgWebAppData=fake'), 'Expected TG hash preserved on restored iframe src: ' + frame.src);

  // Ready signal reveals iframe cleanly (removes both .pending and .restoring)
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_ready'}),
  }));
  assert.strictEqual(layer.classList.contains('pending'), false, 'Expected .pending removed on contact_profile_ready');
  assert.strictEqual(layer.classList.contains('restoring'), false, 'Expected .restoring removed on contact_profile_ready');

  // Entering Moments a second time from the restored contact profile must still preserve original scrollY=420 and contactUrl
  (winListeners.message || []).forEach(fn => fn({
    source: frame.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_navigate', eventData: {url: '/wxcall/?tgWebAppStartParam=m_a_wxid_anna&back=1', keepBack: true}}),
  }));
  const savedRet2 = JSON.parse(storage.getItem('wxDirReturnState:main') || 'null');
  assert(savedRet2 && savedRet2.scrollY === 420, 'Expected second Moments round-trip to preserve original scrollY=420, got: ' + JSON.stringify(savedRet2));
  assert(
    savedRet2 && typeof savedRet2.contactUrl === 'string' && savedRet2.contactUrl.includes('tgWebAppStartParam=c_u_wxid_anna'),
    'Expected second Moments round-trip to preserve contactUrl, got: ' + JSON.stringify(savedRet2),
  );

  // Simulating bfcache return from that second trip remounts a fresh iframe, then Back closes to directory at scrollY=420
  (winListeners.pageshow || []).forEach(fn => fn({persisted: true}));
  await flushMicrotasks();
  assert.strictEqual(layer.hidden, false, 'Expected contact overlay still open after second Moments bfcache return');
  const frame2 = findOne(layer, 'iframe');
  assert(frame2 && frame2 !== frame, 'Expected fresh iframe remounted on second Moments bfcache return');
  (winListeners.message || []).forEach(fn => fn({
    source: frame2.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_ready'}),
  }));
  tgPosted.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: frame2.contentWindow,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'contact_profile_close'}),
  }));
  await flushMicrotasks();
  assert.strictEqual(layer.hidden, true, 'Expected Back on restored contact profile to return to directory');
  assert.strictEqual(findOne(layer, 'iframe'), null, 'Expected iframe removed on close');
  assert.strictEqual(body.classList.contains('modal-open'), false, 'Expected body scroll unlocked on close');
  assert.strictEqual(scrolledY, 420, 'Expected directory scrollY=420 restored when closing restored contact profile');
  assert(
    tgPosted.some(e => e.eventType === 'web_app_setup_back_button' && e.eventData && e.eventData.is_visible === false),
    'Expected TG back button hidden after returning to main directory view',
  );
}

async function runContactEmbeddedScenario(contactJs) {
  const parentMsgs = [];
  const winListeners = {};
  const docListeners = {};
  const storage = makeStorage();
  const byId = {};
  const body = makeEl('body');
  ['viewStage', 'edgeBackPill', 'main', 'modalMask', 'modalSheet', 'lightbox', 'lbImg', 'lbClose', 'toast'].forEach(id => {
    const el = makeEl('div', id);
    if (id === 'modalMask' || id === 'lightbox' || id === 'toast') el.hidden = true;
    byId[id] = el;
    body.appendChild(el);
  });

  let iframeNavigated = null;
  const fakeParent = {
    postMessage(raw, origin) { parentMsgs.push({msg: JSON.parse(raw), origin}); },
  };
  const doc = {
    documentElement: makeEl('html'),
    body,
    getElementById(id) { return byId[id] || findOne(body, '#' + id); },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t), children: []}; },
    createDocumentFragment() { return {isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    querySelector(sel) { return findOne(body, sel); },
  };
  const loc = {
    origin: 'https://example.com',
    _href: 'https://example.com/wxcall/?tgWebAppStartParam=c_u_wxid_anna&back=1&embedded=1#tgWebAppData=fake&tgWebAppVersion=7.0',
    get href() { return this._href; },
    set href(v) { iframeNavigated = String(v); this._href = String(v); },
    hash: '#tgWebAppData=fake&tgWebAppVersion=7.0',
    search: '?tgWebAppStartParam=c_u_wxid_anna&back=1&embedded=1',
    replace(v) { iframeNavigated = String(v); this._href = String(v); },
  };

  const contactPayload = {
    id: 'wxid_anna',
    displayName: '安娜',
    displayNameRendered: '安娜',
    nickname: 'Anna',
    nicknameRendered: 'Anna',
    remark: '安娜',
    relation: 'friend',
    relationLabel: '好友',
    canMessage: true,
    canCall: true,
    canVideoCall: true,
    canEditRemark: true,
    canEditLabels: true,
    canEditPrivacy: true,
    canEditChatSettings: true,
    canStar: true,
    canBlock: true,
    canRemove: true,
    starred: false,
    blocked: false,
    muted: false,
    pinned: false,
    privacy: {chatsOnly: false, hideMyPosts: false, hideTheirPosts: false},
    labels: [],
    momentsPageUrl: '/wxcall/?tgWebAppStartParam=m_a_wxid_anna&back=1',
  };

  const ctx = {
    console,
    URL,
    URLSearchParams,
    Date,
    Math,
    JSON,
    Promise,
    Set,
    Map,
    Array,
    Object,
    RegExp,
    Error,
    Number,
    String,
    Boolean,
    parseInt,
    parseFloat,
    decodeURIComponent,
    encodeURIComponent,
    setTimeout(fn, ms) {
      if (ms === 500) { pollResolve = fn; return 2; }
      return 1;
    },
    clearTimeout() {},
    document: doc,
    location: loc,
    sessionStorage: storage,
    history: {length: 1, back() {}},
    innerWidth: 390,
    innerHeight: 844,
    scrollTo() {},
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null},
    parent: fakeParent,
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    fetch: async (url, opts) => {
      const bodyObj = JSON.parse((opts && opts.body) || '{}');
      if (bodyObj.action === 'get') {
        return {ok: true, status: 200, json: async () => ({ticket: 'ct1', contact: contactPayload, allLabels: []})};
      }
      if (bodyObj.action === 'set_starred') {
        contactPayload.starred = !!bodyObj.starred;
        return {ok: true, status: 200, json: async () => ({ticket: 'ct1', contact: contactPayload, allLabels: []})};
      }
      if (bodyObj.action === 'start_call') {
        return {ok: true, status: 200, json: async () => ({ticket: 'ct1', ok: true, pageUrl: '/wxcall/call/tok1?h=h1'})};
      }
      throw new Error('Unexpected contact fetch action: ' + bodyObj.action);
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(contactJs, ctx);
  await flushMicrotasks();

  // 1) Embedded contact should NOT emit redundant web_app_ready / web_app_expand,
  //    and MUST notify parent via contact_profile_ready after initial render
  assert(
    !parentMsgs.some(m => m.msg.eventType === 'web_app_ready' || m.msg.eventType === 'web_app_expand'),
    'Embedded contact should not re-send web_app_ready/web_app_expand',
  );
  assert(
    parentMsgs.some(m => m.msg.eventType === 'contact_profile_ready' && m.origin === 'https://example.com'),
    'Expected contact_profile_ready after initial embedded render, got: ' + JSON.stringify(parentMsgs),
  );

  // 2) Clicking Moments delegates top-level navigation to parent instead of navigating iframe
  parentMsgs.length = 0;
  const cells = findAll(byId.main, '.cell');
  const momBtn = cells.find(c => findAll(c, '.cell-title').some(t => t.textContent === '朋友圈'));
  assert(momBtn, 'Expected Moments button on contact profile');
  momBtn.dispatchEvent('click');
  assert.strictEqual(iframeNavigated, null, 'Embedded Moments click must not navigate iframe itself');
  assert(
    parentMsgs.some(m => m.msg.eventType === 'contact_profile_navigate' && m.msg.eventData && m.msg.eventData.keepBack === true && m.msg.eventData.url.includes('m_a_wxid_anna')),
    'Expected contact_profile_navigate for Moments, got: ' + JSON.stringify(parentMsgs),
  );

  // 3) Starting a call delegates top-level navigation to parent with keepBack: false
  parentMsgs.length = 0;
  const callBtn = findAll(byId.main, '.hero-act-btn').find(b => b.children.some(ch => ch.textContent === '音视频通话'));
  assert(callBtn, 'Expected call button');
  callBtn.dispatchEvent('click');
  const voiceItem = findAll(byId.modalSheet, '.action-item').find(b => b.children.some(ch => ch.textContent && ch.textContent.includes('语音')));
  assert(voiceItem, 'Expected voice call action item');
  voiceItem.dispatchEvent('click');
  await flushMicrotasks();
  assert.strictEqual(iframeNavigated, null, 'Embedded call start must not navigate iframe itself');
  assert(
    parentMsgs.some(m => m.msg.eventType === 'contact_profile_navigate' && m.msg.eventData && m.msg.eventData.keepBack === false && m.msg.eventData.url.includes('/wxcall/call/tok1')),
    'Expected contact_profile_navigate for call, got: ' + JSON.stringify(parentMsgs),
  );

  // 4) Mutating contact (star toggle) notifies parent with contact_profile_dirty
  parentMsgs.length = 0;
  const switches = findAll(byId.main, '.wx-switch');
  assert(switches.length >= 1, 'Expected switches on contact profile');
  const starSwitch = switches.find(sw => sw.getAttribute('aria-label') === '设为星标朋友');
  assert(starSwitch, 'Expected star switch');
  starSwitch.dispatchEvent('click');
  await flushMicrotasks();
  assert(
    parentMsgs.some(m => m.msg.eventType === 'contact_profile_dirty'),
    'Expected contact_profile_dirty after star mutation, got: ' + JSON.stringify(parentMsgs),
  );

  // 5) Back button on root profile sends contact_profile_close
  parentMsgs.length = 0;
  (winListeners.message || []).forEach(fn => fn({
    source: fakeParent,
    origin: 'https://example.com',
    data: JSON.stringify({eventType: 'back_button_pressed'}),
  }));
  assert(
    parentMsgs.some(m => m.msg.eventType === 'contact_profile_close' && m.origin === 'https://example.com'),
    'Expected contact_profile_close on back press, got: ' + JSON.stringify(parentMsgs),
  );
}

(async () => {
  await runDirectoryScenario(__DIR_JS__);
  await runContactEmbeddedScenario(__CONTACT_JS__);
  console.log('OK');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});
""".replace("__DIR_JS__", json.dumps(dir_js)).replace("__CONTACT_JS__", json.dumps(contact_js))

        res = subprocess.run(
            [node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(res.returncode, 0, f"Node harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_ios_wkwebview_return_recovery_and_back_deadlock_guards_in_node(self):
        """Regression tests for iOS WKWebView black-screen & back-button deadlock recovery."""
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        dir_html = load_text("directory.html")
        contact_html = load_text("contact.html")
        dir_scripts = re.findall(r'<script nonce="__NONCE__">([\s\S]*?)</script>', dir_html)
        contact_scripts = re.findall(r'<script nonce="__NONCE__">([\s\S]*?)</script>', contact_html)
        dir_js = dir_scripts[-1].replace("__CFG__", json.dumps({
            "base": "/wxcall", "eid": "main", "sig": "", "initialTab": "main",
        }))
        contact_js = contact_scripts[-1].replace("__CFG__", json.dumps({
            "base": "/wxcall", "eid": "u_wxid_anna", "sig": "", "initialTab": "", "embedded": True,
        }))

        harness = r"""
const assert = require('assert');
const vm = require('vm');

function makeClassList() {
  const s = new Set();
  return {
    add(...xs) { xs.forEach(x => s.add(x)); },
    remove(...xs) { xs.forEach(x => s.delete(x)); },
    contains(x) { return s.has(x); },
    toggle(x, f) { if (f === undefined) { if (s.has(x)) { s.delete(x); return false; } s.add(x); return true; } if (f) s.add(x); else s.delete(x); return !!f; },
  };
}

function makeEl(tag, id) {
  const attrs = {};
  const listeners = {};
  const el = {
    tagName: tag.toUpperCase(),
    id: id || '',
    className: '',
    hidden: false,
    disabled: false,
    style: {},
    children: [],
    parentNode: null,
    classList: makeClassList(),
    _text: '',
    _src: '',
    offsetHeight: 844,
    get textContent() { return this._text; },
    set textContent(v) { this._text = String(v); this.children = []; },
    set innerHTML(v) { this._html = String(v); this.children = []; },
    get innerHTML() { return this._html || ''; },
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    get isConnected() {
      let cur = this;
      while (cur) {
        if (cur.tagName === 'BODY') return true;
        cur = cur.parentNode;
      }
      return false;
    },
    get src() { return this._src; },
    set src(v) { this._src = String(v); },
    appendChild(child) {
      if (!child) return child;
      if (child.isFragment) {
        child.children.forEach(c => this.appendChild(c));
        return child;
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (!ref) return this.appendChild(child);
      const idx = this.children.indexOf(ref);
      if (idx < 0) return this.appendChild(child);
      child.parentNode = this;
      this.children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatchEvent(type, ev) {
      (listeners[type] || []).slice().forEach(fn => fn(ev || {preventDefault() {}, stopPropagation() {}, target: el}));
    },
    querySelector(sel) { return findOne(this, sel); },
    querySelectorAll(sel) { return findAll(this, sel); },
  };
  if (tag.toLowerCase() === 'iframe') {
    el._received = [];
    el.contentWindow = {
      postMessage(data, origin) { el._received.push({data, origin}); },
    };
  }
  return el;
}

function matchesSel(el, sel) {
  if (!el || !el.tagName || !el.classList) return false;
  if (sel.startsWith('#')) return el.id === sel.slice(1);
  if (sel.startsWith('.')) {
    const cls = sel.slice(1);
    return el.classList.contains(cls) || String(el.className || '').split(/\s+/).includes(cls);
  }
  return el.tagName.toLowerCase() === sel.toLowerCase();
}

function findAll(root, sel, out) {
  out = out || [];
  if (!root || !root.children) return out;
  for (const ch of root.children) {
    if (matchesSel(ch, sel)) out.push(ch);
    findAll(ch, sel, out);
  }
  return out;
}
function findOne(root, sel) { return findAll(root, sel)[0] || null; }

function makeStorage(initial) {
  const m = new Map(Object.entries(initial || {}));
  return {
    get length() { return m.size; },
    key(i) { return Array.from(m.keys())[i] || null; },
    getItem(k) { return m.has(k) ? m.get(k) : null; },
    setItem(k, v) { m.set(k, String(v)); },
    removeItem(k) { m.delete(k); },
  };
}

function makeTimerHub() {
  let nextId = 1;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, {id, fn, ms: Number(ms) || 0});
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    runAll(predicate) {
      const due = Array.from(timers.values()).filter(t => !predicate || predicate(t));
      for (const t of due) {
        if (!timers.has(t.id)) continue;
        timers.delete(t.id);
        t.fn();
      }
      return due.length;
    },
    list() { return Array.from(timers.values()); },
  };
}

async function flushMicrotasks() {
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function bootDirectory(dirJs, savedRetObj) {
  const tgPosted = [];
  const winListeners = {};
  const docListeners = {};
  const timers = makeTimerHub();
  const storage = makeStorage(savedRetObj ? {'wxDirReturnState:main': JSON.stringify(savedRetObj)} : {});
  const byId = {};
  const body = makeEl('body');
  ['viewStage', 'edgeBackPill', 'main', 'azRail', 'azHud', 'modalMask', 'modalSheet', 'toast'].forEach(id => {
    const el = makeEl('div', id);
    if (id === 'modalMask' || id === 'azRail' || id === 'azHud' || id === 'toast') el.hidden = true;
    byId[id] = el;
    body.appendChild(el);
  });
  let scrolledY = 0;
  const fakeParent = { postMessage(raw) { try { tgPosted.push(JSON.parse(raw)); } catch (e) {} } };
  const doc = {
    documentElement: makeEl('html'),
    body,
    hidden: false,
    getElementById(id) { return byId[id] || findOne(body, '#' + id); },
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t), children: []}; },
    createDocumentFragment() { return {isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    querySelector(sel) { return findOne(body, sel); },
  };
  const loc = {
    origin: 'https://example.com',
    href: 'https://example.com/wxcall/?tgWebAppStartParam=d_main#tgWebAppData=fake&tgWebAppVersion=8.0',
    hash: '#tgWebAppData=fake&tgWebAppVersion=8.0',
    search: '?tgWebAppStartParam=d_main',
    replace() {},
  };
  const ctx = {
    console, URL, URLSearchParams, Date, Math, JSON, Promise, Set, Map, Array, Object, RegExp, Error,
    Number, String, Boolean, parseInt, parseFloat, decodeURIComponent, encodeURIComponent,
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    document: doc,
    location: loc,
    sessionStorage: storage,
    history: {length: 2, back() {}},
    innerWidth: 390,
    innerHeight: 844,
    get scrollY() { return scrolledY; },
    scrollTo(x, y) { scrolledY = y; },
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null},
    parent: fakeParent,
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    fetch: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        ticket: 't2',
        pending: false,
        stale: false,
        friends: [{id: 'wxid_anna', name: '安娜', remark: '安娜', letter: 'A', labels: []}],
        groups: [], labels: [], officialAccounts: [], wecom: [], blocked: [],
        counts: {friends: 1, starred: 0, blocked: 0, pendingRequests: 0, chatsOnly: 0, groups: 0, savedGroups: 0, foldedGroups: 0, labels: 0, oa: 0, wecom: 0},
      }),
    }),
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(dirJs, ctx);
  return {body, byId, winListeners, docListeners, timers, tgPosted, fakeParent, getScrolledY: () => scrolledY};
}

async function runTests(dirJs, contactJs) {
  const retPayload = {
    view: 'main',
    groupTab: 'saved',
    activeLabelId: null,
    scrollY: 420,
    contactUrl: '/wxcall/?tgWebAppStartParam=c_u_wxid_anna&back=1&embedded=1',
    ts: Date.now(),
  };

  // A) Reload restore where iframe fires 'load' on a blank/error document WITHOUT contact_profile_ready
  //    must retry once with a fresh iframe, and reveal cleanly once the retried iframe completes handshake
  {
    const env = bootDirectory(dirJs, retPayload);
    await flushMicrotasks();
    const layer = findOne(env.body, '.contact-profile-layer');
    const frame1 = findOne(layer, 'iframe');
    assert(layer && frame1, 'Expected initial restoring overlay and iframe');
    frame1.dispatchEvent('load'); // blank/error page load: no contact_profile_ready ever arrives
    const fired = env.timers.runAll(t => t.ms >= 400 && t.ms <= 1000);
    assert(fired >= 1, 'Expected post-load missing-handshake watchdog timer to be scheduled, timers=' + JSON.stringify(env.timers.list().map(t => t.ms)));
    const frame2 = findOne(layer, 'iframe');
    assert(frame2 && frame2 !== frame1, 'Expected watchdog to retry once with a fresh iframe');
    (env.winListeners.message || []).forEach(fn => fn({
      source: frame2.contentWindow,
      origin: 'https://example.com',
      data: JSON.stringify({eventType: 'contact_profile_ready'}),
    }));
    assert.strictEqual(layer.classList.contains('pending'), false, 'Expected retried iframe to reveal after contact_profile_ready');
    assert.strictEqual(layer.classList.contains('restoring'), false, 'Expected .restoring cleared after contact_profile_ready');
  }

  // B) Reload restore where BOTH attempts stall without contact_profile_ready must fall back to Directory
  //    instead of staying permanently trapped on an opaque dark .restoring screen
  {
    const env = bootDirectory(dirJs, retPayload);
    await flushMicrotasks();
    const layer = findOne(env.body, '.contact-profile-layer');
    const frame1 = findOne(layer, 'iframe');
    assert(frame1, 'Expected restoring iframe');
    // Stall attempt 1 -> retries once
    assert(env.timers.runAll(t => t.ms >= 2000) >= 1, 'Expected stall watchdog timer on attempt 1');
    const frame2 = findOne(layer, 'iframe');
    assert(frame2 && frame2 !== frame1, 'Expected fresh retry iframe after stall');
    // Stall attempt 2 -> closes overlay cleanly back to directory at scrollY=420
    assert(env.timers.runAll(t => t.ms >= 2000) >= 1, 'Expected stall watchdog timer on attempt 2');
    assert.strictEqual(layer.hidden, true, 'Expected overlay to close back to Directory after retry also fails');
    assert.strictEqual(findOne(layer, 'iframe'), null, 'Expected stuck iframe removed on fallback close');
    assert.strictEqual(env.body.classList.contains('modal-open'), false, 'Expected body.modal-open cleared on fallback close');
    assert.strictEqual(env.getScrolledY(), 420, 'Expected directory scrollY=420 restored on fallback close');
  }

  // C) goBack() deadlock guard:
  //    - When iframe is alive and handles back in-page (contact_profile_back_handled), overlay stays open
  //    - When iframe is frozen/unresponsive and never replies, fallback timer closes overlay cleanly
  {
    const env = bootDirectory(dirJs, retPayload);
    await flushMicrotasks();
    const layer = findOne(env.body, '.contact-profile-layer');
    const frame = findOne(layer, 'iframe');
    (env.winListeners.message || []).forEach(fn => fn({
      source: frame.contentWindow,
      origin: 'https://example.com',
      data: JSON.stringify({eventType: 'contact_profile_ready'}),
    }));

    // C1: iframe ACKs in-page back handling -> fallback timer is cancelled and overlay stays open
    (env.winListeners.message || []).forEach(fn => fn({
      source: env.fakeParent,
      origin: 'https://web.telegram.org',
      data: JSON.stringify({eventType: 'back_button_pressed'}),
    }));
    assert(frame._received.some(m => JSON.parse(m.data).eventType === 'back_button_pressed'), 'Expected back forwarded to iframe');
    (env.winListeners.message || []).forEach(fn => fn({
      source: frame.contentWindow,
      origin: 'https://example.com',
      data: JSON.stringify({eventType: 'contact_profile_back_handled'}),
    }));
    env.timers.runAll(t => t.ms >= 100 && t.ms <= 500);
    assert.strictEqual(layer.hidden, false, 'Expected overlay to stay open when iframe ACKed in-page back');

    // C2: iframe is dead/unresponsive and sends no reply -> fallback timer escapes cleanly to Directory
    // Advance past the 160ms back-button debounce
    const realNow = Date.now;
    Date.now = () => realNow() + 500;
    try {
      (env.winListeners.message || []).forEach(fn => fn({
        source: env.fakeParent,
        origin: 'https://web.telegram.org',
        data: JSON.stringify({eventType: 'back_button_pressed'}),
      }));
    } finally {
      Date.now = realNow;
    }
    const firedBackFallback = env.timers.runAll(t => t.ms >= 100 && t.ms <= 500);
    assert(firedBackFallback >= 1, 'Expected goBack fallback timer when iframe does not reply');
    assert.strictEqual(layer.hidden, true, 'Expected unresponsive iframe to close via goBack fallback (no deadlock)');
    assert.strictEqual(env.body.classList.contains('modal-open'), false, 'Expected body scroll unlocked after fallback close');
    assert.strictEqual(env.getScrolledY(), 420, 'Expected directory scrollY=420 restored after fallback close');
  }

  // D) contact.html: throttled rAF still delivers contact_profile_ready via fallback timer (exactly once),
  //    and closing an in-page sub-view/modal sends contact_profile_back_handled (not contact_profile_close)
  {
    const parentMsgs = [];
    const winListeners = {};
    const docListeners = {};
    const timers = makeTimerHub();
    const storage = makeStorage();
    const byId = {};
    const body = makeEl('body');
    ['viewStage', 'edgeBackPill', 'main', 'modalMask', 'modalSheet', 'lightbox', 'lbImg', 'lbClose', 'toast'].forEach(id => {
      const el = makeEl('div', id);
      if (id === 'modalMask' || id === 'lightbox' || id === 'toast') el.hidden = true;
      byId[id] = el;
      body.appendChild(el);
    });
    const fakeParent = { postMessage(raw, origin) { parentMsgs.push({msg: JSON.parse(raw), origin}); } };
    const doc = {
      documentElement: makeEl('html'),
      body,
      getElementById(id) { return byId[id] || findOne(body, '#' + id); },
      createElement(tag) { return makeEl(tag); },
      createTextNode(t) { return {tagName: '#TEXT', textContent: String(t), children: []}; },
      createDocumentFragment() { return {isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}; },
      addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
      querySelector(sel) { return findOne(body, sel); },
    };
    const loc = {
      origin: 'https://example.com',
      href: 'https://example.com/wxcall/?tgWebAppStartParam=c_u_wxid_anna&back=1&embedded=1#tgWebAppData=fake&tgWebAppVersion=8.0',
      hash: '#tgWebAppData=fake&tgWebAppVersion=8.0',
      search: '?tgWebAppStartParam=c_u_wxid_anna&back=1&embedded=1',
      replace() {},
    };
    let queuedRaf = null;
    const ctx = {
      console, URL, URLSearchParams, Date, Math, JSON, Promise, Set, Map, Array, Object, RegExp, Error,
      Number, String, Boolean, parseInt, parseFloat, decodeURIComponent, encodeURIComponent,
      setTimeout: timers.setTimeout,
      clearTimeout: timers.clearTimeout,
      requestAnimationFrame(fn) { queuedRaf = fn; return 1; }, // simulates WebKit throttling rAF on opacity:0 iframe
      document: doc,
      location: loc,
      sessionStorage: storage,
      history: {length: 1, back() {}},
      innerWidth: 390,
      innerHeight: 844,
      scrollTo() {},
      matchMedia() { return {matches: false}; },
      navigator: {clipboard: null},
      parent: fakeParent,
      open() {},
      addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
      fetch: async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          ticket: 'ct1',
          contact: {
            id: 'wxid_anna', displayName: '安娜', displayNameRendered: '安娜',
            relation: 'friend', canEditLabels: true, labels: [],
          },
          allLabels: [{id: 1, name: '朋友'}],
        }),
      }),
    };
    ctx.window = ctx;
    vm.createContext(ctx);
    vm.runInContext(contactJs, ctx);
    await flushMicrotasks();

    // rAF never fired yet -> fallback timer must still deliver contact_profile_ready
    assert.strictEqual(parentMsgs.filter(m => m.msg.eventType === 'contact_profile_ready').length, 0);
    assert(timers.runAll(t => t.ms >= 50 && t.ms <= 250) >= 1, 'Expected fallback timer for contact_profile_ready when rAF is throttled');
    assert.strictEqual(parentMsgs.filter(m => m.msg.eventType === 'contact_profile_ready').length, 1, 'Expected contact_profile_ready delivered via timer fallback');
    if (queuedRaf) queuedRaf();
    assert.strictEqual(parentMsgs.filter(m => m.msg.eventType === 'contact_profile_ready').length, 1, 'Expected contact_profile_ready sent at most once');

    // Open Labels view then press back -> must emit contact_profile_back_handled (not contact_profile_close)
    const cells = findAll(byId.main, '.cell');
    const lblCell = cells.find(c => findAll(c, '.cell-title').some(t => t.textContent === '标签'));
    assert(lblCell, 'Expected Labels cell on contact profile');
    lblCell.dispatchEvent('click');
    parentMsgs.length = 0;
    (winListeners.message || []).forEach(fn => fn({
      source: fakeParent,
      origin: 'https://example.com',
      data: JSON.stringify({eventType: 'back_button_pressed'}),
    }));
    assert(
      parentMsgs.some(m => m.msg.eventType === 'contact_profile_back_handled'),
      'Expected contact_profile_back_handled when closing in-page labels view, got: ' + JSON.stringify(parentMsgs),
    );
    assert(
      !parentMsgs.some(m => m.msg.eventType === 'contact_profile_close'),
      'In-page labels back must not close the entire embedded profile',
    );

    // E) Left-edge swipe touchcancel must NOT commit goBack (prevents colliding with iOS native swipe)
    parentMsgs.length = 0;
    (docListeners.touchstart || []).forEach(fn => fn({touches: [{clientX: 10, clientY: 200}]}));
    (docListeners.touchmove || []).forEach(fn => fn({touches: [{clientX: 140, clientY: 202}], preventDefault() {}}));
    (docListeners.touchcancel || []).forEach(fn => fn({}));
    timers.runAll();
    assert(
      !parentMsgs.some(m => m.msg.eventType === 'contact_profile_close'),
      'touchcancel on left-edge swipe must cancel and snap back instead of committing close',
    );
  }
}

runTests(__DIR_JS__, __CONTACT_JS__).then(() => console.log('OK')).catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});
""".replace("__DIR_JS__", json.dumps(dir_js)).replace("__CONTACT_JS__", json.dumps(contact_js))

        res = subprocess.run(
            [node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(res.returncode, 0, f"Node harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_head_theme_bootstrap_prevents_light_flash_in_node(self):
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        pages = [
            ("directory.html", "#f5f6f8"),
            ("contact.html", "#f5f6f8"),
            ("moments.html", "#ffffff"),
            ("group.html", "#f5f6f8"),
        ]
        extracted = []
        for fname, light_bg in pages:
            html = load_text(fname)
            style_pos = html.find("<style>")
            self.assertGreater(style_pos, 0, f"{fname} missing <style>")
            head_prefix = html[:style_pos]
            m = re.search(r'<script nonce="__NONCE__">([\s\S]*?)</script>', head_prefix)
            self.assertIsNotNone(m, f"{fname} must have an early theme bootstrap <script> before <style>")
            self.assertIn("color-scheme: dark", html, f"{fname} must declare color-scheme: dark for dark theme")
            extracted.append({"name": fname, "lightBg": light_bg, "js": m.group(1)})

        harness = r"""
const assert = require('assert');
const vm = require('vm');
const pages = __PAGES__;

function runBoot(js, {hash = '', storedTheme = '', sysDark = false}) {
  const attrs = {};
  const style = {};
  const store = {};
  if (storedTheme) store.tgWebAppThemeParams = storedTheme;
  const ctx = {
    location: {hash},
    sessionStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
      setItem(k, v) { store[k] = String(v); },
    },
    matchMedia() { return {matches: sysDark}; },
    document: {
      documentElement: {
        style,
        setAttribute(k, v) { attrs[k] = String(v); },
      },
    },
    JSON,
    parseInt,
    decodeURIComponent,
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(js, ctx);
  return {attrs, style, store};
}

for (const p of pages) {
  // 1) Windows Light OS + Telegram Dark Theme in location.hash -> must immediately paint dark
  const r1 = runBoot(p.js, {
    hash: '#tgWebAppData=fake&tgWebAppThemeParams=' + encodeURIComponent(JSON.stringify({bg_color: '#17212b'})),
    sysDark: false,
  });
  assert.strictEqual(r1.attrs['data-theme'], 'dark', p.name + ': expected dark data-theme from hash');
  assert.strictEqual(r1.style.colorScheme, 'dark', p.name + ': expected dark colorScheme');
  assert.strictEqual(r1.style.backgroundColor, '#0e0e11', p.name + ': expected dark initial background');

  // 2) sessionStorage fallback (when navigated without hash theme params)
  const r2 = runBoot(p.js, {
    hash: '',
    storedTheme: JSON.stringify({bg_color: '#18222d'}),
    sysDark: false,
  });
  assert.strictEqual(r2.attrs['data-theme'], 'dark', p.name + ': expected dark data-theme from sessionStorage');
  assert.strictEqual(r2.style.backgroundColor, '#0e0e11', p.name + ': expected dark background from sessionStorage');

  // 3) Telegram Light Theme overrides dark OS
  const r3 = runBoot(p.js, {
    hash: '#tgWebAppThemeParams=' + encodeURIComponent(JSON.stringify({bg_color: '#ffffff'})),
    sysDark: true,
  });
  assert.strictEqual(r3.attrs['data-theme'], 'light', p.name + ': expected light data-theme');
  assert.strictEqual(r3.style.colorScheme, 'light', p.name + ': expected light colorScheme');
  assert.strictEqual(r3.style.backgroundColor, p.lightBg, p.name + ': expected light background ' + p.lightBg);
}
console.log('OK');
""".replace("__PAGES__", json.dumps(extracted))

        res = subprocess.run(
            [node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(res.returncode, 0, f"Theme bootstrap harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("OK", res.stdout)

    async def test_group_meta_persists_in_sqlite_survives_idle_prune_restart_and_revalidates_on_version_change(self):
        from unittest.mock import patch
        from bridge.webapp import server as srv_mod

        left_room = "9834973782@chatroom"
        removed_wecom = "505@im.chatroom"
        self.daemon.minimal_group_list = True
        self.daemon.groups[ROOM_SAVED].update({
            "remark": "核心群V1",
            "savedToContacts": True,
            "isInGroup": True,
            "version": "1",
        })
        self.daemon.groups[ROOM_OTHER].update({
            "savedToContacts": False,
            "isInGroup": True,
            "version": "1",
        })
        self.daemon.add_group(left_room, "已退群", isInGroup=False, savedToContacts=False, version="1")
        self.daemon.add_group(removed_wecom, "已删企微群", isInGroup=None, savedToContacts=False, version="1")
        self.daemon.group_detail_errors[removed_wecom] = (409, "group_contact_unavailable")

        app = self.b.web_app
        app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)

        def _detail_calls() -> list[str]:
            return [
                p.rsplit("/groups/", 1)[1]
                for m, p in self.daemon.http_calls
                if m == "GET" and "/groups/" in p and "/members" not in p
            ]

        # 1) Cold load enriches all <=200 groups, excludes left/removed groups, and persists group meta to SQLite
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            first = await r.json()
        self.assertFalse(first["summaryGroups"])
        self.assertEqual({g["id"] for g in first["groups"]}, {ROOM_SAVED, ROOM_OTHER})
        self.assertEqual(set(_detail_calls()), {ROOM_SAVED, ROOM_OTHER, left_room, removed_wecom})

        # 2) 10-minute idle prune wipes RAM caches; next directory load restores group meta from SQLite with 0 detail calls
        access_ts = time.monotonic()
        app._last_web_access_at = access_ts
        with patch.object(srv_mod, "schedule_trim_memory"):
            await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
        self.assertEqual(len(app._group_meta_cache), 0)
        self.assertIsNone(app._directory_cache)

        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_idle = await r.json()
        self.assertFalse(after_idle["summaryGroups"])
        self.assertEqual({g["id"] for g in after_idle["groups"]}, {ROOM_SAVED, ROOM_OTHER})
        self.assertEqual(_detail_calls(), [])

        # 3) Simulated process restart (no RAM cache and no directory:v1 snapshot) reuses SQLite group meta by version
        app._group_meta_cache.clear()
        app._directory_cache = None
        if hasattr(app, "_group_meta_disk_owner"):
            app._group_meta_disk_owner = ""
        self.b.store.set("directory:v1", "")

        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_restart = await r.json()
        self.assertFalse(after_restart["summaryGroups"])
        self.assertEqual({g["id"] for g in after_restart["groups"]}, {ROOM_SAVED, ROOM_OTHER})
        self.assertEqual(_detail_calls(), [])

        # 4) When one group's catalog version changes (e.g. re-joined or updated), only that group is re-fetched
        self.daemon.groups[left_room]["isInGroup"] = True
        self.daemon.groups[left_room]["version"] = "2"
        app.invalidate_directory()
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_ver = await r.json()
        self.assertEqual(_detail_calls(), [left_room])
        self.assertEqual({g["id"] for g in after_ver["groups"]}, {ROOM_SAVED, ROOM_OTHER, left_room})

    async def test_background_batched_group_enrichment_for_over_200_groups_persists_and_excludes_left_groups(self):
        from unittest.mock import patch
        from bridge.webapp import directory as dir_mod, server as srv_mod

        self.daemon.minimal_group_list = True
        left_ids = {f"880{i}@chatroom" for i in range(5)}
        for i in range(205):
            gid = f"880{i}@chatroom"
            self.daemon.add_group(
                gid, f"大群{i}", isInGroup=(gid not in left_ids), savedToContacts=False, version="1",
            )

        app = self.b.web_app
        app.invalidate_all_caches()
        app._bg_prewarm_enabled = True
        self.b.wx_state = "online"
        owner_init = _make_init_data(self.bot_token, 999)

        active_calls = 0
        max_concurrent = 0
        orig_group = self.b.wx.group

        async def tracked_group(room: str) -> dict:
            nonlocal active_calls, max_concurrent
            active_calls += 1
            if active_calls > max_concurrent:
                max_concurrent = active_calls
            try:
                await asyncio.sleep(0)
                return await orig_group(room)
            finally:
                active_calls -= 1

        with (
            patch.object(self.b.wx, "group", side_effect=tracked_group),
            patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0),
        ):
            async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
                self.assertEqual(r.status, 200)
                first = await r.json()
            self.assertTrue(first["summaryGroups"])
            task = getattr(app, "_group_meta_enrich_task", None)
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=10.0)

        self.assertLessEqual(max_concurrent, dir_mod._GROUP_BG_ENRICH_CONCURRENCY)

        # After background batched enrichment finishes, directory serves clean filtered groups with summaryGroups=False
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            done = await r.json()
        self.assertFalse(done["summaryGroups"])
        done_ids = {g["id"] for g in done["groups"]}
        self.assertTrue(left_ids.isdisjoint(done_ids))
        self.assertEqual(done["counts"]["groups"], 202)

        # Idle 10-minute prune clears RAM, yet next load restores SQLite group meta and stays filtered with 0 detail calls
        access_ts = time.monotonic()
        app._last_web_access_at = access_ts
        with patch.object(srv_mod, "schedule_trim_memory"):
            await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
        self.assertEqual(len(app._group_meta_cache), 0)

        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_idle = await r.json()
        self.assertFalse(after_idle["summaryGroups"])
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_idle["groups"]}))
        self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))

        # Explicit refresh on >200 groups must not resurrect known left groups while re-validating in background
        with patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0):
            async with self.http.post(
                f"{self.base}/directory/groups/data",
                json={"initData": owner_init, "refresh": True},
            ) as r:
                self.assertEqual(r.status, 200)
                refreshed = await r.json()
            self.assertTrue(left_ids.isdisjoint({g["id"] for g in refreshed["groups"]}))
            bg_task = getattr(app, "_group_meta_enrich_task", None)
            if bg_task is not None:
                await asyncio.wait_for(bg_task, timeout=10.0)

    async def test_left_group_snapshot_guards_null_is_in_group_and_leave_actions(self):
        from unittest.mock import AsyncMock, patch
        from bridge.webapp import server as srv_mod

        # 1) A catalog row with isInGroup=None + savedToContacts=False must still be verified via GET /groups/{id}
        removed_wecom = "606@im.chatroom"
        self.daemon.minimal_group_list = False
        self.daemon.add_group(removed_wecom, "已删企微群", isInGroup=None, savedToContacts=False)
        self.daemon.group_detail_errors[removed_wecom] = (409, "group_contact_unavailable")

        app = self.b.web_app
        app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)

        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertNotIn(removed_wecom, {g["id"] for g in data["groups"]})

        # 2) Clean disk snapshot (summaryGroups=False) is not overwritten by a partial stop_enrich snapshot,
        #    and a stale summaryGroups=True disk snapshot is never short-circuited as fresh by _progressive_directory
        self.daemon.minimal_group_list = True
        left_room = "777@chatroom"
        self.daemon.add_group(left_room, "临时退群", isInGroup=False, savedToContacts=False, version="1")
        app.invalidate_all_caches()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            clean = await r.json()
        self.assertFalse(clean["summaryGroups"])
        self.assertNotIn(left_room, {g["id"] for g in clean["groups"]})

        # Force an aborted enrichment on refresh: must not overwrite clean disk snapshot with summaryGroups=True
        self.daemon.group_detail_errors[ROOM_SAVED] = (409, "profile_unavailable")
        self.daemon.group_detail_errors[ROOM_OTHER] = (409, "profile_unavailable")
        self.daemon.group_detail_errors[left_room] = (409, "profile_unavailable")
        async with self.http.post(
            f"{self.base}/directory/groups/data",
            json={"initData": owner_init, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
        loaded = await app._load_directory_snapshot(app._directory_identity())
        self.assertIsNotNone(loaded)
        self.assertFalse(loaded[0].get("summaryGroups"))
        self.assertNotIn(left_room, {g["id"] for g in loaded[0]["groups"]})

        # Clear detail errors; write a summaryGroups=True disk snapshot and verify _progressive_directory refreshes it
        for k in (ROOM_SAVED, ROOM_OTHER, left_room):
            self.daemon.group_detail_errors.pop(k, None)
        app.invalidate_all_caches()
        dirty_snap = dict(clean, summaryGroups=True, groups=list(clean["groups"]) + [{"id": left_room, "name": "临时退群"}])
        await app._save_directory_snapshot(app._directory_identity(), dirty_snap)
        app._directory_dirty = False
        async with self.http.post(
            f"{self.base}/directory/groups/data",
            json={"initData": owner_init, "progressive": True},
        ) as r:
            self.assertEqual(r.status, 200)
            prog = await r.json()
        while prog.get("pending"):
            async with self.http.post(
                f"{self.base}/directory/groups/data",
                json={"initData": owner_init, "progressive": True, "poll": True},
            ) as r:
                self.assertEqual(r.status, 200)
                prog = await r.json()
        self.assertFalse(prog.get("summaryGroups"))
        self.assertNotIn(left_room, {g["id"] for g in prog["groups"]})

        # 3) Mini App leave immediately records left status in SQLite even if daemon lags in flipping isInGroup
        self.daemon.groups[ROOM_OTHER]["isInGroup"] = True
        self.daemon.group_members[ROOM_OTHER] = [{"id": SELF_ID, "displayName": "我"}]
        async with self.http.post(
            f"{self.base}/group/i_202/data",
            json={"initData": owner_init, "action": "leave"},
        ) as r:
            self.assertEqual(r.status, 200)
        access_ts = time.monotonic()
        app._last_web_access_at = access_ts
        with patch.object(srv_mod, "schedule_trim_memory"):
            await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_leave = await r.json()
        self.assertNotIn(ROOM_OTHER, {g["id"] for g in after_leave["groups"]})

        # 4) Telegram /leave (_ui_leave) also marks group left and persists it
        ev = SimpleNamespace(
            answer=AsyncMock(),
            edit=AsyncMock(),
            chat_id=-902,
            message_id=10,
        )
        with patch.object(self.b, "_edit_ui_msg", new=AsyncMock()):
            await self.b._ui_leave(ev, {"room": ROOM_SAVED, "title": "核心研发群", "key": "k-leave-1"})
        with patch.object(srv_mod, "schedule_trim_memory"):
            await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 1500.0)
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_tg_leave = await r.json()
        self.assertNotIn(ROOM_SAVED, {g["id"] for g in after_tg_leave["groups"]})

    async def test_directory_sync_and_contact_refresh_fetch_latest_friend_avatars(self):
        from tests.fakes import _png

        old_av = _png(color=(10, 20, 30))
        new_av = _png(color=(220, 40, 40))
        new_av_missing = _png(color=(40, 180, 90))
        owner_init = _make_init_data(self.bot_token, 999)

        # FRIEND_A already has a stale cached avatar in daemon; FRIEND_C has none cached yet
        self.daemon.avatar_bytes[FRIEND_A] = old_av
        self.daemon.avatar_latest_bytes[FRIEND_A] = new_av
        self.daemon.avatar_latest_bytes[FRIEND_C] = new_av_missing

        # 1) Normal directory load stays cache-only (no POST /avatars/.../refresh; returns old avatar / 204)
        self.daemon.avatar_refresh_requests.clear()
        async with self.http.post(f"{self.base}/directory/main/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            initial = await r.json()
        by_id = {f["id"]: f for f in initial["friends"]}
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{by_id[FRIEND_A]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), old_av)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{by_id[FRIEND_C]['avatarUrl']}") as r:
            self.assertEqual(r.status, 204)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])

        # 2) Explicit directory sync_contacts enables one-shot on-demand avatar refresh for visible requested contacts
        async with self.http.post(
            f"{self.base}/directory/main/data",
            json={"initData": owner_init, "action": "sync_contacts"},
        ) as r:
            self.assertEqual(r.status, 200)
            synced = await r.json()
        synced_by_id = {f["id"]: f for f in synced["friends"]}
        self.assertIn("rg=", synced_by_id[FRIEND_A]["avatarUrl"])

        # Visible requested contacts get refreshed to latest bytes (both stale-cached FRIEND_A and previously-missing FRIEND_C)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{synced_by_id[FRIEND_A]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), new_av)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{synced_by_id[FRIEND_C]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), new_av_missing)
        # Unrequested friends (e.g. FRIEND_L) were NOT proactively spammed with refresh calls
        refreshed_uids = [u for u, _ in self.daemon.avatar_refresh_requests]
        self.assertEqual(refreshed_uids, [FRIEND_A, FRIEND_C])

        # Re-requesting the same refresh URL does NOT re-trigger POST /avatars/{id}/refresh (deduped per sync)
        self.daemon.avatar_refresh_requests.clear()
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{synced_by_id[FRIEND_A]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), new_av)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])

        # Group avatar URLs stay cache-only even after sync_contacts
        synced_groups = {g["id"]: g for g in synced["groups"]}
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{synced_groups[ROOM_SAVED]['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])

        # 3) Contact Profile Mini App refresh forces avatar refresh too
        newer_av = _png(color=(90, 90, 230))
        self.daemon.avatar_latest_bytes[FRIEND_L] = newer_av
        self.daemon.avatar_bytes[FRIEND_L] = old_av
        self.daemon.avatar_refresh_requests.clear()
        contact_link = self.b.web_app.contact_link(FRIEND_L, signed=True)
        contact_eid = contact_link.split("/contact/", 1)[1].split("?", 1)[0]
        async with self.http.post(
            f"{self.base}/contact/{contact_eid}/data",
            json={"initData": owner_init, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            ct_data = await r.json()
        self.assertIn(FRIEND_L, [u for u, _ in self.daemon.avatar_refresh_requests])
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{ct_data['contact']['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), newer_av)

    async def test_left_groups_stay_excluded_across_ttl_thread_events_sync_leave_and_preview(self):
        from unittest.mock import patch
        from bridge.web import load_text
        from bridge.webapp import directory as dir_mod, server as srv_mod

        self.daemon.minimal_group_list = True
        self.daemon.omit_group_version = True
        left_ids = {f"990{i}@chatroom" for i in range(5)}
        for i in range(205):
            gid = f"990{i}@chatroom"
            self.daemon.add_group(
                gid, f"核验群{i}", isInGroup=(gid not in left_ids), savedToContacts=False,
            )

        app = self.b.web_app
        app.invalidate_all_caches()
        app._bg_prewarm_enabled = True
        self.b.wx_state = "online"
        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Cold load >200 versionless groups schedules background enrichment and exposes groupsEnriching=True
        with patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0):
            async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
                self.assertEqual(r.status, 200)
                first = await r.json()
            self.assertTrue(first["summaryGroups"])
            self.assertTrue(first.get("groupsEnriching"))
            task = app._group_meta_enrich_task
            self.assertIsNotNone(task)
            await asyncio.wait_for(task, timeout=10.0)

        # 2) Versionless catalog entries >1h old (in RAM and after idle prune/restart) must NOT resurrect left groups
        stale_mono = time.monotonic() - (dir_mod._GROUP_META_CACHE_TTL + 600.0)
        stale_wall = time.time() - (dir_mod._GROUP_META_CACHE_TTL + 600.0)
        for gid, (meta_v, ver_v, _) in list(app._group_meta_cache.items()):
            app._group_meta_cache[gid] = (meta_v, ver_v, stale_mono)
            app._group_meta_wall_ts[gid] = stale_wall
        app._group_meta_disk_dirty = True
        await app._save_group_meta_snapshot(app._directory_identity())

        # 2a) Active RAM past 1h without idle prune
        app.invalidate_directory()
        with patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0):
            async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
                self.assertEqual(r.status, 200)
                after_ram_ttl = await r.json()
            if app._group_meta_enrich_task is not None:
                await asyncio.wait_for(app._group_meta_enrich_task, timeout=10.0)
        self.assertFalse(after_ram_ttl["summaryGroups"])
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_ram_ttl["groups"]}))

        # 2b) After idle prune + SQLite restore past 1h on versionless catalog
        for gid, (meta_v, ver_v, _) in list(app._group_meta_cache.items()):
            app._group_meta_cache[gid] = (meta_v, ver_v, stale_mono)
            app._group_meta_wall_ts[gid] = stale_wall
        app._group_meta_disk_dirty = True
        access_ts = time.monotonic()
        app._last_web_access_at = access_ts
        with patch.object(srv_mod, "schedule_trim_memory"):
            await app.prune_idle_caches(idle_seconds=600.0, now=access_ts + 700.0)
        self.assertEqual(len(app._group_meta_cache), 0)
        with patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0):
            async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
                self.assertEqual(r.status, 200)
                after_disk_ttl = await r.json()
            if app._group_meta_enrich_task is not None:
                await asyncio.wait_for(app._group_meta_enrich_task, timeout=10.0)
        self.assertFalse(after_disk_ttl["summaryGroups"])
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_disk_ttl["groups"]}))

        # 3) Versioned catalog entries >1h old in RAM (without idle prune) must still hit without detail calls
        self.daemon.omit_group_version = False
        for gid, (meta_v, _, _) in list(app._group_meta_cache.items()):
            app._group_meta_cache[gid] = (meta_v, "1", stale_mono)
        app.invalidate_directory()
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_ver_ram_ttl = await r.json()
        self.assertFalse(after_ver_ram_ttl["summaryGroups"])
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_ver_ram_ttl["groups"]}))
        self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))

        # 4) SSE thread.updated (on active + left groups) & bulk group.updated (groupId=None) preserve tombstones
        for gid in ("9900@chatroom", "9901@chatroom", "9905@chatroom"):
            await self.b.handle_event({"kind": "thread.updated", "data": {"threadId": gid}})
        await self.b.handle_event({"kind": "group.updated", "data": {"groupId": None}})
        self.daemon.http_calls.clear()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_sse = await r.json()
        self.assertFalse(after_sse["summaryGroups"])
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_sse["groups"]}))
        self.assertFalse(any(m == "GET" and "/groups/" in p for m, p in self.daemon.http_calls))

        # 5) Explicit sync_contacts on >200 groups must NOT resurrect known left groups
        with patch.object(dir_mod, "_GROUP_BG_ENRICH_YIELD", 0.0):
            async with self.http.post(
                f"{self.base}/directory/groups/data",
                json={"initData": owner_init, "action": "sync_contacts"},
            ) as r:
                self.assertEqual(r.status, 200)
                after_sync = await r.json()
            if app._group_meta_enrich_task is not None:
                await asyncio.wait_for(app._group_meta_enrich_task, timeout=10.0)
        self.assertTrue(left_ids.isdisjoint({g["id"] for g in after_sync["groups"]}))

        # 6) Leaving an unbridged group followed immediately by SSE group.updated (while daemon still lags
        #    with isInGroup=True) must keep the left group excluded AND filter stale disk previews
        unbridged_room = "9906@chatroom"
        self.daemon.groups[unbridged_room]["isInGroup"] = True
        self.daemon.group_members[unbridged_room] = [{"id": SELF_ID, "displayName": "我"}]
        async with self.http.post(
            f"{self.base}/group/r_9906/data",
            json={"initData": owner_init, "action": "leave"},
        ) as r:
            self.assertEqual(r.status, 200)
        # Simulate lagging daemon: still reports isInGroup=True and fires group.updated for the unbridged group
        self.daemon.groups[unbridged_room]["isInGroup"] = True
        await self.b.handle_event({
            "kind": "group.updated",
            "data": {"groupId": unbridged_room, "source": "native_mutation"},
        })
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_unbridged_leave = await r.json()
        self.assertNotIn(unbridged_room, {g["id"] for g in after_unbridged_leave["groups"]})

        # 7) Opening a left group in Group Mini App immediately invalidates cached directory state
        opened_left = "9907@chatroom"
        self.daemon.groups[opened_left]["isInGroup"] = False
        self.daemon.group_members[opened_left] = []
        self.assertIsNotNone(app._directory_cache)
        async with self.http.post(f"{self.base}/group/r_9907/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
        self.assertIsNone(app._directory_cache)
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            after_open_left = await r.json()
        self.assertNotIn(opened_left, {g["id"] for g in after_open_left["groups"]})

        # 8) Progressive disk snapshot (fresh hit and preview) filters known left tombstones immediately
        disk_left = "9908@chatroom"
        app._directory_cache = None
        app._directory_dirty = False
        app.mark_group_left(disk_left)
        await app._save_group_meta_snapshot(app._directory_identity())
        # Simulate process restart where directory:v1 still contains disk_left, but group_meta:v1 has tombstone
        app._group_meta_cache.clear()
        app._group_explicit_left.clear()
        app._group_meta_disk_owner = ""
        app._directory_cache = None
        app._directory_dirty = False
        async with self.http.post(
            f"{self.base}/directory/groups/data",
            json={"initData": owner_init, "progressive": True},
        ) as r:
            self.assertEqual(r.status, 200)
            prog_disk = await r.json()
        self.assertNotIn(disk_left, {g["id"] for g in prog_disk["groups"]})

        # 9) Frontend guards: directory.html does not cache summaryGroups to sessionStorage and polls groupsEnriching
        dir_html = load_text("directory.html")
        self.assertIn("groupsEnriching", dir_html)
        self.assertIn("!data.summaryGroups", dir_html)
        group_html = load_text("group.html")
        self.assertIn("data.group.isInGroup === false", group_html)

    async def test_small_group_list_excludes_per_group_profile_unavailable_and_self_absent_groups(self):
        from bridge.web import load_text

        self.daemon.minimal_group_list = True
        owner_init = _make_init_data(self.bot_token, 999)

        # Simulate a ~30-group account with:
        # 1) Active ordinary & WeCom groups (some with synced members including self, some unsynced/empty)
        self.daemon.groups[ROOM_SAVED].update({"isInGroup": True, "savedToContacts": True, "version": "1"})
        self.daemon.group_members[ROOM_SAVED] = [
            {"id": SELF_ID, "displayName": "我"},
            {"id": FRIEND_L, "displayName": "林梅"},
        ]
        self.daemon.groups[ROOM_OTHER].update({"isInGroup": None, "savedToContacts": False, "version": "1"})
        self.daemon.group_members[ROOM_OTHER] = [
            {"id": SELF_ID, "displayName": "我"},
            {"id": WECOM_USER, "displayName": "陈经理"},
        ]
        unsynced_active = "310@chatroom"
        self.daemon.add_group(unsynced_active, "未同步成员群", isInGroup=True, savedToContacts=False, version="1")
        # unsynced_active has no cached members ([]), must NOT be falsely excluded

        # 2) Two exited WeCom groups whose GET /groups/{id} always returns 409 profile_unavailable
        unavail_wecom_1 = "321@im.chatroom"
        unavail_wecom_2 = "322@im.chatroom"
        self.daemon.add_group(unavail_wecom_1, "已退企微群1", isInGroup=None, savedToContacts=False, version="1")
        self.daemon.add_group(unavail_wecom_2, "已退企微群2", isInGroup=None, savedToContacts=False, version="1")
        self.daemon.group_detail_errors[unavail_wecom_1] = (409, "profile_unavailable")
        self.daemon.group_detail_errors[unavail_wecom_2] = (409, "profile_unavailable")

        # 3) Exited ordinary group and exited WeCom group whose GET /groups/{id} returns 200 OK
        #    with isInGroup=True / None, yet their populated member list does NOT contain SELF_ID
        absent_ordinary = "331@chatroom"
        absent_wecom = "332@im.chatroom"
        self.daemon.add_group(absent_ordinary, "列表无我普通群", isInGroup=True, savedToContacts=False, version="1")
        self.daemon.group_members[absent_ordinary] = [
            {"id": FRIEND_A, "displayName": "安娜"},
            {"id": FRIEND_L, "displayName": "林梅"},
        ]
        self.daemon.add_group(absent_wecom, "列表无我企微群", isInGroup=None, savedToContacts=False, version="1")
        self.daemon.group_members[absent_wecom] = [
            {"id": WECOM_USER, "displayName": "陈经理"},
        ]

        # 4) Ordinary exited group with explicit isInGroup=False listed AFTER the profile_unavailable WeCom groups
        explicit_left = "340@chatroom"
        self.daemon.add_group(explicit_left, "明确已退群", isInGroup=False, savedToContacts=False, version="1")

        # Add more normal active groups to mirror a ~30-group account
        for i in range(24):
            gid = f"35{i:02d}@chatroom"
            self.daemon.add_group(gid, f"正常群{i}", isInGroup=True, savedToContacts=False, version="1")
            self.daemon.group_members[gid] = [{"id": SELF_ID, "displayName": "我"}]

        app = self.b.web_app
        app.invalidate_all_caches()
        async with self.http.post(f"{self.base}/directory/groups/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()

        self.assertFalse(data["summaryGroups"])
        got_ids = {g["id"] for g in data["groups"]}
        # Active groups (synced and unsynced) stay
        self.assertIn(ROOM_SAVED, got_ids)
        self.assertIn(ROOM_OTHER, got_ids)
        self.assertIn(unsynced_active, got_ids)
        # Per-group profile_unavailable WeCom groups, self-absent groups, and explicit isInGroup=False are ALL excluded
        for gone in (unavail_wecom_1, unavail_wecom_2, absent_ordinary, absent_wecom, explicit_left):
            self.assertNotIn(gone, got_ids, f"Expected {gone} to be excluded")

        # Group Mini App directly opening a self-absent group also marks isInGroup=False and canLeave=False
        async with self.http.post(f"{self.base}/group/r_331/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            g_state = await r.json()
        self.assertFalse(g_state["group"]["isInGroup"])
        self.assertFalse(g_state["group"]["canLeave"])

        # Frontend refreshes stale directory cache if open_group ever receives 403
        dir_html = load_text("directory.html")
        self.assertIn("open_group", dir_html)
        self.assertIn("status === 403", dir_html)


if __name__ == "__main__":
    unittest.main()
