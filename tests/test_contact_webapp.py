"""WeChat Contact Profile & Label Editor Mini App tests."""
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
from tests.test_labels import LabelDaemon

BOB = "wxid_bob"
OPENIM = "7881300001@openim"
ROOM = "room@chatroom"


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


class ContactMiniAppDaemon(LabelDaemon):
    def __init__(self):
        super().__init__()
        self.stale_once: bool = False
        self.keep_remark_pending_until_refresh: bool = False
        self.refresh_calls: list[str] = []
        self.discovery_fn = None
        self.wecom_fold_async: bool = False
        self.fold_op_override: dict | None = None
        self.remark_images: dict[str, tuple[bytes, str, str]] = {}
        self.remark_image_error: tuple[int, str] | None = None
        self.description_unsupported: bool = False
        self.remark_image_seq: int = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        m = request.method
        if len(rest) == 3 and rest[0] == "threads" and rest[2] in ("notifications", "pin", "fold") and m == "PUT":
            tid = rest[1]
            body = json.loads(request.content) if request.content else {}
            key = request.headers.get("idempotency-key")
            if rest[2] == "fold":
                assert key is None, "thread fold must not send Idempotency-Key"
            self.calls.append((m, "/".join(rest), body, key))
            if tid not in self.threads:
                self.add_thread(tid, tid, kind="direct")
            if rest[2] == "notifications":
                muted = bool(body.get("muted"))
                self.threads[tid]["muted"] = muted
                if not muted and not tid.endswith("@openim") and "folded" in self.threads[tid]:
                    self.threads[tid]["folded"] = False
            elif rest[2] == "pin":
                self.threads[tid]["pinned"] = bool(body.get("pinned"))
            else:
                want_fold = bool(body.get("folded"))
                if want_fold and not self.threads[tid].get("muted"):
                    return httpx.Response(409, json={"error": {"code": "fold_requires_mute"}})
                if self.fold_op_override is not None:
                    self.contact_op = {"id": "ctop", **self.fold_op_override}
                    return httpx.Response(202, json={"id": "ctop", "state": "queued"})
                if not (self.wecom_fold_async and tid.endswith("@openim")):
                    self.threads[tid]["folded"] = want_fold
                    if want_fold:
                        self.threads[tid]["pinned"] = False
            return httpx.Response(202, json={"id": "ctop", "state": "queued"})
        if len(rest) == 3 and rest[0] == "contacts" and rest[2] == "refresh" and m == "POST":
            cid = rest[1]
            self.refresh_calls.append(cid)
            if cid in self.contacts:
                self.contacts[cid]["remarkPending"] = False
            return httpx.Response(202, json={"id": "ctop", "state": "queued"})
        if len(rest) == 3 and rest[0] == "contacts" and rest[2] == "remark-image":
            cid = rest[1]
            if self.remark_image_error is not None:
                st, code = self.remark_image_error
                return httpx.Response(st, json={"error": {"code": code}})
            if m == "GET":
                hit = self.remark_images.get(cid)
                if hit is None:
                    return httpx.Response(404, json={"error": {"code": "contact_remark_image_not_set"}})
                raw, ctype, rev = hit
                return httpx.Response(200, content=raw, headers={"content-type": ctype, "etag": f'"{rev}"'})
            if m == "PUT":
                assert request.headers.get("idempotency-key") is None, "remark-image PUT must not send Idempotency-Key"
                raw = bytes(request.content or b"")
                ctype = request.headers.get("content-type") or "image/jpeg"
                self.remark_image_seq += 1
                rev = f"ri-rev-{self.remark_image_seq}"
                self.remark_images[cid] = (raw, ctype, rev)
                self.calls.append((m, "/".join(rest), {"size": len(raw), "contentType": ctype}, None))
                c = self.contacts.setdefault(cid, {"id": cid, "displayName": cid})
                c["remarkImageRevision"] = rev
                return httpx.Response(200, json=c)
            if m == "DELETE":
                assert request.headers.get("idempotency-key") is None, "remark-image DELETE must not send Idempotency-Key"
                self.remark_images.pop(cid, None)
                self.calls.append((m, "/".join(rest), None, None))
                c = self.contacts.setdefault(cid, {"id": cid, "displayName": cid})
                c["remarkImageRevision"] = None
                return httpx.Response(200, json=c)
        if len(rest) == 2 and rest[0] == "contacts" and m == "PATCH":
            body_d = json.loads(request.content) if request.content else {}
            if isinstance(body_d, dict) and "description" in body_d:
                assert request.headers.get("idempotency-key") is None, "description PATCH must not send Idempotency-Key"
                if self.description_unsupported:
                    return httpx.Response(400, json={"error": {"code": "invalid_request"}})
                if self.stale_once:
                    self.stale_once = False
                    c = self.contacts.get(rest[1])
                    if c is not None:
                        c["privacyVersion"] = str(c.get("privacyVersion") or "v") + "_fresh"
                    return httpx.Response(412, json={"error": {"code": "stale_contact_privacy"}})
                self.calls.append((m, "/".join(rest), body_d, None))
                c = self.contacts.get(rest[1])
                if c is not None:
                    c["description"] = body_d["description"]
                return httpx.Response(202, json={"id": "ctop", "state": "queued"})
        if self.stale_once and len(rest) == 2 and rest[0] == "contacts" and m == "PATCH":
            self.stale_once = False
            c = self.contacts.get(rest[1])
            if c is not None:
                c["privacyVersion"] = str(c.get("privacyVersion") or "v") + "_fresh"
            return httpx.Response(412, json={"error": {"code": "stale_contact_privacy"}})
        if rest == ["search", "contacts"] and m == "POST" and self.discovery_fn is not None:
            body = json.loads(request.content) if request.content else {}
            self.request_calls.append((m, "/".join(rest), body, request.headers.get("idempotency-key")))
            return self.discovery_fn(body)
        resp = super().handler(request)
        if (
            self.keep_remark_pending_until_refresh
            and len(rest) == 2
            and rest[0] == "contacts"
            and m == "PATCH"
            and resp.status_code == 202
        ):
            body = json.loads(request.content) if request.content else {}
            if "remark" in body and rest[1] in self.contacts:
                self.contacts[rest[1]]["remarkPending"] = True
        return resp


class ContactMiniAppTests(unittest.IsolatedAsyncioTestCase):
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
        self.daemon = ContactMiniAppDaemon()
        self.daemon.avatar_refreshed.extend([BOB, OPENIM])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._remark_poll = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_label(1, "同事", 0)
        self.daemon.add_label(2, "客户", 1)
        self.daemon.add_label(3, "VIP", 2)

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB,
            "小王",
            alias="bob_wx",
            nickname="Wang",
            remark="小王",
            region={"country": "CN", "province": "上海", "city": "上海"},
            signature="测试签名[微笑]",
            gender=1,
            relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
            labels=[{"id": 1, "name": "同事"}],
        )
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_thread(OPENIM, "企微顾问", kind="direct")
        self.daemon.add_contact(
            OPENIM,
            "企微顾问",
            nickname="企微顾问",
            relation="friend",
            privacyUnavailable="ordinary_contact_required",
        )
        self.b.store.link(OPENIM, -601, "企微顾问")

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_contact_and_labels_commands_send_compact_mini_app_buttons(self):
        # /contact and /info match /moments prompt text and single-button layout
        for cmd in ("/contact", "/info"):
            await self.b.on_tg_message(tg_event(-600, 10, cmd))
            msg = self.b.bot.sent[-1]
            self.assertEqual(msg.text, _MOMENTS_OPEN_PROMPT)
            self.assertEqual(len(msg.kwargs["buttons"]), 1)
            self.assertEqual(len(msg.kwargs["buttons"][0]), 1)
            btn = msg.kwargs["buttons"][0][0]
            self.assertEqual(btn.text, "好友资料")
            self.assertEqual(_btn_url(btn), f"https://t.me/mybot/app?startapp=c_u_{BOB}")
        self.assertEqual(self.daemon.calls, [])

        # /labels inside bridged friend chat opens directly to the label editor tab
        await self.b.on_tg_message(tg_event(-600, 11, "/labels"))
        lbl_msg = self.b.bot.sent[-1]
        self.assertEqual(lbl_msg.text, _MOMENTS_OPEN_PROMPT)
        self.assertEqual(len(lbl_msg.kwargs["buttons"]), 1)
        self.assertEqual(lbl_msg.kwargs["buttons"][0][0].text, "编辑标签")
        self.assertEqual(_btn_url(lbl_msg.kwargs["buttons"][0][0]), f"https://t.me/mybot/app?startapp=c_l_{BOB}")

        # OpenIM contact with "@" uses opaque x_<hex> token
        await self.b.on_tg_message(tg_event(-601, 12, "/contact"))
        openim_url = _btn_url(self.b.bot.sent[-1].kwargs["buttons"][0][0])
        self.assertIsNotNone(openim_url)
        self.assertIn("?startapp=c_x_", openim_url)
        openim_eid = openim_url.split("?startapp=c_", 1)[1]
        self.assertEqual(self.b.web_app._resolve_contact_entry(openim_eid), (OPENIM, ""))

        # Group chats still refused cleanly
        await self.b.on_tg_message(tg_event(-602, 13, "/contact"))
        self.assertIn("微信群聊", self.b.bot.sent[-1].text)
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        await self.b.on_tg_message(tg_event(-602, 14, "/labels"))
        self.assertIn("微信群不支持联系人标签", self.b.bot.sent[-1].text)
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

    async def test_shell_auth_avatar_and_signed_browser_mode(self):
        # 1) Mini App startapp shells (profile vs labels tab)
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=c_u_{BOB}") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("好友资料", html_page)
            self.assertIn(f'"eid": "u_{BOB}"', html_page)
            self.assertIn('"initialTab": ""', html_page)
            self.assertIn("maximum-scale=1, user-scalable=no", html_page)
            self.assertIn("overflow-x: clip", html_page)
            self.assertIn("web_app_setup_swipe_behavior", html_page)
            self.assertIn("web_app_setup_back_button", html_page)
            self.assertIn("setupEdgeSwipeBack", html_page)
            self.assertIn("scheduleSyncPoll", html_page)
            self.assertNotIn("backdrop-filter", html_page)
            self.assertIn("default-src 'none'", r.headers["Content-Security-Policy"])

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=c_l_{BOB}") as r:
            self.assertEqual(r.status, 200)
            html_lbl = await r.text()
            self.assertIn(f'"eid": "l_{BOB}"', html_lbl)
            self.assertIn('"initialTab": "labels"', html_lbl)

        # 2) Auth rejection: missing auth, non-owner initData, invalid/group eid
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={}) as r:
            self.assertEqual(r.status, 403)

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": _make_init_data(self.bot_token, 12345)},
        ) as r:
            self.assertEqual(r.status, 403)
            self.assertIn("只有桥接账号本人", (await r.json())["error"])

        async with self.http.post(
            f"{self.base}/contact/x_missingtoken/data",
            json={"initData": _make_init_data(self.bot_token, 999)},
        ) as r:
            self.assertEqual(r.status, 404)

        # 3) Authorized profile fetch & scoped avatar proxy
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]
        c = data["contact"]
        self.assertEqual(c["id"], BOB)
        self.assertEqual(c["displayName"], "小王")
        self.assertEqual(c["alias"], "bob_wx")
        self.assertEqual(c["region"], "上海")
        self.assertEqual(c["gender"], "male")
        self.assertEqual(c["relation"], "friend")
        self.assertEqual(c["labels"], [{"id": 1, "name": "同事"}])
        self.assertTrue(c["canEditRemark"])
        self.assertTrue(c["canEditLabels"])
        self.assertTrue(c["canRemove"])
        self.assertEqual(len(data["allLabels"]), 3)

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{c['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)

        # Cannot probe another user's avatar with Bob's ticket
        async with self.http.get(f"{self.base}/contact/u_{BOB}/avatar/wxid_other?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 4) Signed HTTPS browser mode when web_app_name is empty
        plain_wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed_url = plain_wa.contact_link(BOB)
        self.assertIn(f"https://example.com/wxcall/contact/u_{BOB}?sig=", signed_url)
        sig = signed_url.split("sig=", 1)[1]
        self.b.web_app.app_name = ""
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)
            signed_data = await r.json()
        self.assertIn("?sig=", signed_data["contact"]["momentsPageUrl"])
        self.assertIn("&back=1", signed_data["contact"]["momentsPageUrl"])

    async def test_remark_privacy_labels_crud_refresh_and_remove_contact(self):
        owner_init = _make_init_data(self.bot_token, 999)

        # Initial load to get ticket
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            ticket = (await r.json())["ticket"]

        # 1) Update remark (with stale_contact_privacy auto-retry)
        self.daemon.stale_once = True
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_remark", "remark": "新备注"},
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
        self.assertTrue(res["ok"])
        self.assertEqual(res["contact"]["remark"], "新备注")
        self.assertEqual(self.daemon.contacts[BOB]["remark"], "新备注")

        # Clear remark
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_remark", "remark": ""},
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
        self.assertEqual(res["contact"]["remark"], "")
        self.assertIsNone(self.daemon.contacts[BOB]["remark"])

        # 2) Toggle Moments privacy + chatsOnly + stale retry
        self.daemon.stale_once = True
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_privacy", "field": "hideMyPosts", "value": True},
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
        self.assertEqual(
            res["contact"]["privacy"],
            {"chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": False},
        )

        # Switching to chatsOnly clears both Moments flags
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_privacy", "field": "chatsOnly", "value": True},
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
        self.assertEqual(
            res["contact"]["privacy"],
            {"chatsOnly": True, "hideMyPosts": False, "hideTheirPosts": False},
        )

        # Invalid privacy field rejected
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_privacy", "field": "bogus", "value": True},
        ) as r:
            self.assertEqual(r.status, 400)

        # 3) Label CRUD + save_labels + refresh_labels
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "create_label", "name": "坏,名字"},
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "create_label", "name": "球友"},
        ) as r:
            self.assertEqual(r.status, 200)
            created_res = await r.json()
        new_lid = created_res["createdLabel"]["id"]
        self.assertEqual(created_res["createdLabel"]["name"], "球友")

        # Save labels for contact (with stale retry)
        self.daemon.stale_once = True
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "save_labels", "labelIds": [1, new_lid, 1]},
        ) as r:
            self.assertEqual(r.status, 200)
            saved_res = await r.json()
        self.assertEqual([lb["id"] for lb in saved_res["contact"]["labels"]], [1, new_lid])

        # Rename label
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "rename_label", "labelId": new_lid, "name": "羽毛球友"},
        ) as r:
            self.assertEqual(r.status, 200)
            ren_res = await r.json()
        self.assertTrue(any(lb["id"] == new_lid and lb["name"] == "羽毛球友" for lb in ren_res["allLabels"]))

        # Delete label
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "delete_label", "labelId": new_lid},
        ) as r:
            self.assertEqual(r.status, 200)
            del_res = await r.json()
        self.assertFalse(any(lb["id"] == new_lid for lb in del_res["allLabels"]))
        self.assertEqual([lb["id"] for lb in del_res["contact"]["labels"]], [1])

        # Refresh labels & live contact refresh
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "refresh_labels"},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("已从微信刷新标签", (await r.json())["message"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "get", "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["message"], "已从微信刷新资料")

        # 4) Remove contact
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "remove_contact"},
        ) as r:
            self.assertEqual(r.status, 200)
            rem_res = await r.json()
        self.assertEqual(rem_res["contact"]["relation"], "non_contact")
        self.assertFalse(rem_res["contact"]["canRemove"])
        self.assertFalse(rem_res["contact"]["canEditLabels"])

    async def test_remark_pending_reconciles_via_get_reconcile(self):
        self.daemon.keep_remark_pending_until_refresh = True
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "set_remark", "remark": "测试备注"},
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
        ticket = res["ticket"]
        self.assertEqual(res["contact"]["remark"], "测试备注")
        self.assertTrue(res["contact"]["remarkPending"])

        # Reconcile poll actively refreshes the contact on the daemon to clear stale remarkPending
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "get", "reconcile": True},
        ) as r:
            self.assertEqual(r.status, 200)
            rec = await r.json()
        self.assertIn(BOB, self.daemon.refresh_calls)
        self.assertEqual(rec["contact"]["remark"], "测试备注")
        self.assertFalse(rec["contact"]["remarkPending"])

    async def test_contact_cache_command_prewarm_and_back_button_receivers(self):
        import asyncio

        owner_init = _make_init_data(self.bot_token, 999)
        # 1) HTML shell includes all Telegram Desktop/iOS/Android/Web BackButton receivers & SWR cache
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=c_u_{BOB}&back=1") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("TelegramGameProxy.receiveEvent", html_page)
            self.assertIn("TelegramGameProxy_receiveEvent", html_page)
            self.assertIn("syncTgChrome(false, backToPrev, true)", html_page)
            self.assertIn("wxMiniAppBackStack", html_page)
            self.assertIn("wxContactCache:", html_page)

        # 2) Command-triggered prewarm when live background caching is enabled
        self.b.web_app._bg_prewarm_enabled = True
        self.daemon.calls.clear()
        await self.b.on_tg_message(tg_event(-600, 30, "/info"))
        await asyncio.sleep(0.05)
        self.assertIn(BOB, self.b.web_app._contact_cache)
        self.assertIsNotNone(self.b.web_app._labels_cache)

        # Opening Contact Mini App now hits RAM cache with zero additional daemon calls
        self.daemon.calls.clear()
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertEqual(data["contact"]["id"], BOB)
        self.assertEqual(self.daemon.calls, [])

        # Repeated read also hits cache; explicit refresh bypasses cache
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": data["ticket"], "action": "get", "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
        self.assertIn(BOB, self.daemon.refresh_calls)

    async def test_v42_contact_region_object_and_wecom_label_guard(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.contacts[BOB]["region"] = {
            "country": "CN",
            "province": "Guangdong",
            "city": "Shenzhen",
        }
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob_data = await r.json()
        self.assertEqual(bob_data["contact"]["region"], "广东 深圳")
        self.assertFalse(bob_data["contact"]["isWecom"])
        self.assertTrue(bob_data["contact"]["canEditLabels"])

        # WeCom contact with v4.2.0 privacyVersion + privacyUnavailable + structured ContactRegion
        wecom_id = "25984000001@openim"
        self.daemon.add_contact(
            wecom_id, "陈经理", nickname="陈经理", relation="friend",
            privacyVersion="w1", privacyUnavailable="ordinary_contact_required",
            region={"country": "US", "province": "California", "city": None},
        )
        link = self.b.web_app.contact_link(wecom_id)
        eid = link.split("startapp=c_", 1)[1]
        async with self.http.post(
            f"{self.base}/contact/{eid}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            wc = await r.json()
        self.assertTrue(wc["contact"]["isWecom"])
        self.assertEqual(wc["contact"]["region"], "美国 加利福尼亚州")
        self.assertTrue(wc["contact"]["canEditRemark"])
        self.assertTrue(wc["contact"]["canRemove"])
        self.assertFalse(wc["contact"]["canEditLabels"])

        # Direct save_labels RPC for WeCom contact is rejected with 400 before hitting daemon
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/contact/{eid}/data",
            json={"ticket": wc["ticket"], "action": "save_labels", "labelIds": [1]},
        ) as r:
            self.assertEqual(r.status, 400)
            err = await r.json()
        self.assertIn("企业微信联系人不支持设置标签", err["error"])
        self.assertEqual(self.daemon.calls, [])
        self.assertIn("!c.isWecom", load_text("contact.html"))

    async def test_v42_contact_source_added_at_and_wecom_profile_fields(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.contacts[BOB]["source"] = {"code": 30, "kind": "qr_code"}
        self.daemon.contacts[BOB]["addedAt"] = "2026-06-15T10:30:00Z"
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob_data = await r.json()
        self.assertEqual(bob_data["contact"]["source"], "通过扫一扫添加")
        self.assertEqual(bob_data["contact"]["addedAt"], "2026-06-15")
        self.assertIsNone(bob_data["contact"]["wecomInfo"])

        wecom_id = "25984000008@openim"
        self.daemon.add_contact(
            wecom_id, "林架构", nickname="林架构", relation="friend",
            privacyVersion="w2", privacyUnavailable="ordinary_contact_required",
            source={"code": 14, "kind": "group_chat"},
            addedAt="2026-07-01T18:00:00Z",
            classification={
                "category": "openim",
                "openIm": {
                    "wordings": [{"languageId": 1, "text": "星辰科技"}],
                    "channelsUsername": "v2_demo_channels",
                    "customInfo": [
                        {"title": "职位", "text": "技术总监", "iconUrl": None, "imageUrls": [], "action": None},
                        {
                            "title": "官网", "text": "访问主页", "iconUrl": None, "imageUrls": [],
                            "action": {"type": 1, "url": "https://example.com", "tel": None, "mailTo": None, "name": None, "pagePath": None},
                        },
                    ],
                },
            },
        )
        eid = self.b.web_app.contact_link(wecom_id).split("startapp=c_", 1)[1]
        async with self.http.post(
            f"{self.base}/contact/{eid}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            wc = await r.json()
        self.assertEqual(wc["contact"]["source"], "通过群聊添加")
        self.assertEqual(wc["contact"]["addedAt"], "2026-07-02")
        self.assertEqual(wc["contact"]["wecomInfo"]["company"], "星辰科技")
        self.assertEqual(wc["contact"]["wecomInfo"]["channelsUsername"], "v2_demo_channels")
        self.assertEqual(len(wc["contact"]["wecomInfo"]["customInfo"]), 2)
        self.assertEqual(wc["contact"]["wecomInfo"]["customInfo"][1]["url"], "https://example.com")
        self.assertIn("wecomInfo", load_text("contact.html"))

        # SSE thread.updated invalidates cached contact entry
        self.assertIn(BOB, self.b.web_app._contact_cache)
        await self.b.handle_event({"kind": "thread.updated", "data": {"threadId": BOB}})
        self.assertNotIn(BOB, self.b.web_app._contact_cache)

    async def test_v42_contact_chat_settings_mute_and_pin(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.add_thread(BOB, "老王")
        self.daemon.threads[BOB].update({"muted": False, "pinned": False})
        self.daemon.add_thread(OPENIM, "李经理")
        self.daemon.threads[OPENIM].update({"muted": True, "pinned": False})

        # 1) Ordinary friend reads muted/pinned from thread & toggles both
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob = await r.json()
        self.assertTrue(bob["contact"]["canEditChatSettings"])
        self.assertFalse(bob["contact"]["muted"])
        self.assertFalse(bob["contact"]["pinned"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": bob["ticket"], "action": "set_mute", "muted": True},
        ) as r:
            self.assertEqual(r.status, 200)
            muted_res = await r.json()
        self.assertTrue(muted_res["contact"]["muted"])
        self.assertEqual(muted_res["message"], "已开启消息免打扰")
        self.assertEqual(self.daemon.calls[-1][:3], ("PUT", f"threads/{BOB}/notifications", {"muted": True}))

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": muted_res["ticket"], "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            pinned_res = await r.json()
        self.assertTrue(pinned_res["contact"]["pinned"])
        self.assertTrue(pinned_res["contact"]["muted"])
        self.assertEqual(pinned_res["message"], "已置顶该聊天")
        self.assertEqual(self.daemon.calls[-1][:3], ("PUT", f"threads/{BOB}/pin", {"pinned": True}))

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": pinned_res["ticket"], "action": "set_pin", "pinned": False},
        ) as r:
            self.assertEqual(r.status, 200)
            unpinned_res = await r.json()
        self.assertFalse(unpinned_res["contact"]["pinned"])
        self.assertEqual(unpinned_res["message"], "已取消置顶")

        # 2) WeCom (@openim) contact also supports mute & pin
        wc_eid = self.b.web_app.contact_link(OPENIM).split("startapp=c_", 1)[1]
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            wc = await r.json()
        self.assertTrue(wc["contact"]["canEditChatSettings"])
        self.assertTrue(wc["contact"]["muted"])
        self.assertFalse(wc["contact"]["pinned"])

        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc["ticket"], "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_pin = await r.json()
        self.assertTrue(wc_pin["contact"]["pinned"])
        self.assertEqual(self.daemon.calls[-1][:3], ("PUT", f"threads/{OPENIM}/pin", {"pinned": True}))

        # 3) Non-contact hides chat settings switches
        stranger = "wxid_stranger_chat"
        self.daemon.add_contact(stranger, "陌生人", relation="non_contact")
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            st = await r.json()
        self.assertFalse(st["contact"]["canEditChatSettings"])
        self.assertIsNone(st["contact"]["muted"])
        self.assertIsNone(st["contact"]["pinned"])

        html_src = load_text("contact.html")
        for needle in ("聊天设置", "消息免打扰", "置顶聊天", "set_mute", "set_pin"):
            self.assertIn(needle, html_src)

    async def test_contact_open_chat_and_start_voice_video_call(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.add_thread(BOB, "老王")
        self.b._calls_sock = SimpleNamespace(closed=False)
        self.b._calls_caps = {"directAudio": True, "directVideo": True}

        # 1) Profile exposes canMessage, canCall, canVideoCall for friends
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob = await r.json()
        self.assertTrue(bob["contact"]["canMessage"])
        self.assertTrue(bob["contact"]["canCall"])
        self.assertTrue(bob["contact"]["canVideoCall"])

        # 2) open_chat returns jump URL for existing linked chat
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": bob["ticket"], "action": "open_chat", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 200)
            oc = await r.json()
        self.assertTrue(oc["existed"])
        self.assertIn("title", oc)

        # 3) start_call creates voice & video dial requests with valid /call/<token>?h=... pageUrl
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": oc["ticket"], "action": "start_call", "callType": "voice", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 200)
            vc = await r.json()
        self.assertEqual(vc["callType"], "voice")
        self.assertIn("/wxcall/call/", vc["pageUrl"])
        self.assertIn("?h=", vc["pageUrl"])
        v_token = vc["pageUrl"].split("/wxcall/call/", 1)[1].split("?", 1)[0]
        self.assertEqual(self.b.web_app.tokens[v_token][0], "dial")

        # Video call replaces previous idle dial request cleanly (no Telegram edit_message error when chat_id is None)
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vc["ticket"], "action": "start_call", "callType": "video", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 200)
            vid = await r.json()
        self.assertEqual(vid["callType"], "video")
        vid_token = vid["pageUrl"].split("/wxcall/call/", 1)[1].split("?", 1)[0]
        self.assertEqual(self.b.web_app.tokens[vid_token][0], "vdial")

        # Served /call/<token> shell responds 200 with Call page
        async with self.http.get(f"{self.base}/call/{vid_token}") as r:
            self.assertEqual(r.status, 200)
            call_html = await r.text()
        self.assertIn("web_app_setup_back_button", call_html)

        # 4) Rejects video call when daemon only supports voice; rejects calls when socket offline
        self.b._calls_caps = {"directAudio": True, "directVideo": False}
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vid["ticket"], "action": "start_call", "callType": "video"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("视频通话", (await r.json())["error"])

        self.b._calls_sock = None
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vid["ticket"], "action": "start_call", "callType": "voice"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("通话信令未连接", (await r.json())["error"])

        # 5) Official Account hides canCall while keeping canMessage; non_contact hides both
        oa = "gh_demo_oa"
        self.daemon.add_contact(oa, "测试号", relation="unknown", classification={"category": "business"})
        async with self.http.post(
            f"{self.base}/contact/u_{oa}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            oa_data = await r.json()
        self.assertTrue(oa_data["contact"]["canMessage"])
        self.assertFalse(oa_data["contact"]["canCall"])

        html_src = load_text("contact.html")
        for needle in ("发消息", "音视频通话", "open_chat", "start_call", "视频通话", "语音通话"):
            self.assertIn(needle, html_src)

    async def test_contact_start_call_uses_native_voip_and_closes_when_ready(self):
        from telethon import types
        from bridge.web import load_text
        from tests.fakes import _FakeCallsSocket
        from tests.test_voip import FakeVoipClient, make_fake_ntgcalls_module

        owner_init = _make_init_data(self.bot_token, 999)
        self.daemon.add_thread(BOB, "老王")
        self.b._calls_sock = _FakeCallsSocket()
        self.b._calls_caps = {"directAudio": True, "directVideo": True}

        voip_client = FakeVoipClient(authorized=True, me_id=778, need_2fa=False)
        voip_client.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
        ntg_mod, _ = make_fake_ntgcalls_module()
        self.b.voip_user = voip_client
        self.b._voip_client_injected = True
        self.b._ntg_module_override = ntg_mod
        await self.b.start_voip_if_authorized()
        self.assertTrue(self.b.voip_ready)

        # 1) Profile exposes nativeVoipCall=True and canVideoCall based on voip_can_dial
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": owner_init, "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob = await r.json()
        self.assertTrue(bob["contact"]["canCall"])
        self.assertTrue(bob["contact"]["canVideoCall"])
        self.assertTrue(bob["contact"]["nativeVoipCall"])

        # 2) start_call voice triggers native VoIP ring and requests Mini App auto-close (no web pageUrl)
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": bob["ticket"], "action": "start_call", "callType": "voice", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 200)
            vc = await r.json()
        self.assertTrue(vc["ok"])
        self.assertEqual(vc["callType"], "voice")
        self.assertTrue(vc["nativeVoip"])
        self.assertTrue(vc["closeApp"])
        self.assertNotIn("pageUrl", vc)
        self.assertNotIn("callUrl", vc)

        for _ in range(40):
            if any(type(req).__name__ == "RequestCallRequest" for req in voip_client.requests):
                break
            await asyncio.sleep(0.01)
        reqs = [req for req in voip_client.requests if type(req).__name__ == "RequestCallRequest"]
        self.assertEqual(len(reqs), 1)
        self.assertFalse(reqs[-1].video)

        # 3) Concurrent start_call while a native call is ringing returns 400 busy error
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vc["ticket"], "action": "start_call", "callType": "voice", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("正在进行的原生通话", (await r.json())["error"])

        # Tear down active VoIP ring, then test native video call
        await self.b._teardown_active_voip_call(discard_tg=True, reason="hangup")
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vc["ticket"], "action": "start_call", "callType": "video", "name": "老王"},
        ) as r:
            self.assertEqual(r.status, 200)
            vid = await r.json()
        self.assertTrue(vid["nativeVoip"])
        self.assertTrue(vid["closeApp"])
        self.assertEqual(vid["callType"], "video")
        for _ in range(40):
            if len([req for req in voip_client.requests if type(req).__name__ == "RequestCallRequest"]) >= 2:
                break
            await asyncio.sleep(0.01)
        reqs2 = [req for req in voip_client.requests if type(req).__name__ == "RequestCallRequest"]
        self.assertEqual(len(reqs2), 2)
        self.assertTrue(reqs2[-1].video)
        await self.b._teardown_active_voip_call(discard_tg=True, reason="hangup")

        # 4) When voip_video_codec='off', canVideoCall is False and video start_call is rejected
        self.b.cfg.bridge.voip_video_codec = "off"
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": vid["ticket"], "action": "get"},
        ) as r:
            self.assertEqual(r.status, 200)
            bob_off = await r.json()
        self.assertFalse(bob_off["contact"]["canVideoCall"])
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": bob_off["ticket"], "action": "start_call", "callType": "video"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("视频通话", (await r.json())["error"])
        self.b.cfg.bridge.voip_video_codec = "h264"

        # 5) Pausing VoIP restores web pageUrl fallback
        self.b.store.set("voip_enabled", "0")
        self.assertFalse(self.b.voip_ready)
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": bob_off["ticket"], "action": "start_call", "callType": "voice"},
        ) as r:
            self.assertEqual(r.status, 200)
            web_res = await r.json()
        self.assertFalse(web_res.get("nativeVoip", False))
        self.assertIn("/wxcall/call/", web_res["pageUrl"])

        # 6) Contact Mini App frontend handles nativeVoip + web_app_close
        html_src = load_text("contact.html")
        self.assertIn("res.nativeVoip", html_src)
        self.assertIn("web_app_close", html_src)

    async def test_add_group_member_friend_flags_discover_send_and_accept(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) canAddFriend flags across non_contact regular/WeCom vs friend/self/OA/system/kefu
        stranger = "wxid_grp_stranger"
        wecom_stranger = "7881300077@openim"
        kefu = "7881300088@kefu.openim"
        oa_non = "gh_non_contact_oa"
        sys_non = "filehelper"
        self.daemon.add_contact(stranger, "群成员甲", nickname="群成员甲", relation="non_contact")
        self.daemon.add_contact(wecom_stranger, "企微群友", nickname="企微群友", relation="non_contact")
        self.daemon.add_contact(kefu, "客服", nickname="客服", relation="non_contact")
        self.daemon.add_contact(oa_non, "未关注号", relation="non_contact", classification={"category": "business"})
        self.daemon.add_contact(sys_non, "文件传输助手", relation="non_contact", classification={"category": "system"})
        self.daemon.add_contact("wxid_me", "我自己", relation="non_contact")

        async def _get_contact(uid: str) -> tuple[str, dict]:
            eid = self.b.web_app.contact_link(uid).split("startapp=c_", 1)[1]
            async with self.http.post(
                f"{self.base}/contact/{eid}/data",
                json={"initData": owner_init, "action": "get"},
            ) as r:
                self.assertEqual(r.status, 200)
                return eid, await r.json()

        self.assertFalse((await _get_contact(BOB))[1]["contact"]["canAddFriend"])
        self.assertFalse((await _get_contact("wxid_me"))[1]["contact"]["canAddFriend"])
        self.assertFalse((await _get_contact(oa_non))[1]["contact"]["canAddFriend"])
        self.assertFalse((await _get_contact(sys_non))[1]["contact"]["canAddFriend"])
        self.assertFalse((await _get_contact(kefu))[1]["contact"]["canAddFriend"])

        _, st_data = await _get_contact(stranger)
        self.assertTrue(st_data["contact"]["canAddFriend"])
        wc_eid, wc_data = await _get_contact(wecom_stranger)
        self.assertTrue(wc_data["contact"]["canAddFriend"])

        # 2) Regular non-friend member: resolves missing alias via group_member(ROOM, stranger),
        #    calls search/contacts WITHOUT groupId, then sends request with greeting & chatsOnly
        self.daemon.group_members[ROOM] = [
            {"id": stranger, "displayName": "群成员甲", "nickname": "群成员甲", "alias": "stranger_wx_alias"},
        ]
        self.b.web_app._remember_member_room(stranger, ROOM)
        self.daemon.discovery = {
            "source": "wechat",
            "recipientRef": "ref_grp_1",
            "contactId": None,
            "request": None,
        }
        self.daemon.request_calls.clear()
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={"ticket": st_data["ticket"], "action": "discover_add"},
        ) as r:
            self.assertEqual(r.status, 200)
            disc = await r.json()
        self.assertTrue(disc["discovery"]["ok"])
        self.assertEqual(disc["discovery"]["query"], "stranger_wx_alias")
        self.assertEqual(disc["discovery"]["recipientRef"], "ref_grp_1")
        self.assertFalse(disc["discovery"]["isWecom"])
        self.assertEqual(
            self.daemon.request_calls[-1][:3],
            ("POST", "search/contacts", {"query": "stranger_wx_alias"}),
        )

        # Validation errors on send_friend_request
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={"ticket": disc["ticket"], "action": "send_friend_request", "recipientRef": ""},
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={
                "ticket": disc["ticket"],
                "action": "send_friend_request",
                "recipientRef": "ref_grp_1",
                "greeting": "x" * 301,
            },
        ) as r:
            self.assertEqual(r.status, 400)

        # Send with greeting + chatsOnly
        self.daemon.contact_op = {"id": "ctop", "state": "succeeded", "result": {}}
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={
                "ticket": disc["ticket"],
                "action": "send_friend_request",
                "recipientRef": "ref_grp_1",
                "greeting": "你好，我是读书群里的",
                "chatsOnly": True,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            sent = await r.json()
        self.assertTrue(sent["ok"])
        self.assertTrue(sent["requestSent"])
        self.assertIn("仅聊天", sent["message"])
        m, path, body, idem = self.daemon.request_calls[-1]
        self.assertEqual((m, path), ("POST", "contact-requests"))
        self.assertEqual(body["recipientRef"], "ref_grp_1")
        self.assertEqual(body["message"], "你好，我是读书群里的")
        self.assertTrue(body["privacy"]["chatsOnly"])
        self.assertTrue(bool(idem))

        # 3) Auto-discovery rejected -> 200 with discovery.ok=False + explanation; manual query succeeds
        stranger2 = "wxid_no_alias_member"
        self.daemon.add_contact(stranger2, "跟单A", nickname="跟单A", relation="non_contact")
        _, st2_data = await _get_contact(stranger2)

        def _disc_handler(body: dict) -> httpx.Response:
            if body.get("query") == "manual_wechat_id":
                return httpx.Response(200, json={
                    "displayName": "manual_wechat_id",
                    "source": "wechat",
                    "recipientRef": "ref_manual_ok",
                    "contactId": None,
                    "request": None,
                })
            return httpx.Response(400, json={"error": {"code": "contact_discovery_rejected"}})

        self.daemon.discovery_fn = _disc_handler
        async with self.http.post(
            f"{self.base}/contact/u_{stranger2}/data",
            json={"ticket": st2_data["ticket"], "action": "discover_add"},
        ) as r:
            self.assertEqual(r.status, 200)
            rej = await r.json()
        self.assertFalse(rej["discovery"]["ok"])
        self.assertEqual(rej["discovery"]["errorCode"], "contact_discovery_rejected")
        self.assertIn("agent-wechat", rej["discovery"]["error"])

        async with self.http.post(
            f"{self.base}/contact/u_{stranger2}/data",
            json={"ticket": rej["ticket"], "action": "discover_add", "query": "manual_wechat_id"},
        ) as r:
            self.assertEqual(r.status, 200)
            man = await r.json()
        self.assertTrue(man["discovery"]["ok"])
        self.assertTrue(man["discovery"]["manual"])
        self.assertEqual(man["discovery"]["recipientRef"], "ref_manual_ok")
        self.daemon.discovery_fn = None

        # 4) WeCom (@openim) group member: passes @chatroom (never @im.chatroom), blocks chatsOnly,
        #    and refreshes contact state when wecomOutcome="added"
        self.b.web_app._remember_member_room(wecom_stranger, ROOM)
        self.b.web_app._remember_member_room(wecom_stranger, "88@im.chatroom")
        self.daemon.discovery = {
            "source": "wecom",
            "recipientRef": "ref_wc_1",
            "contactId": None,
            "request": None,
        }
        self.daemon.request_calls.clear()
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc_data["ticket"], "action": "discover_add"},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_disc = await r.json()
        self.assertTrue(wc_disc["discovery"]["ok"])
        self.assertTrue(wc_disc["discovery"]["isWecom"])
        self.assertEqual(
            self.daemon.request_calls[-1][:3],
            ("POST", "search/contacts", {"query": wecom_stranger, "groupId": ROOM}),
        )

        # Blocks chatsOnly for WeCom
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={
                "ticket": wc_disc["ticket"],
                "action": "send_friend_request",
                "recipientRef": "ref_wc_1",
                "greeting": "你好",
                "chatsOnly": True,
                "isWecom": True,
            },
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("企业微信", (await r.json())["error"])

        # wecomOutcome="added" refreshes contact state
        self.daemon.contacts[wecom_stranger]["relation"] = "friend"
        self.daemon.contact_op = {
            "id": "ctop",
            "state": "succeeded",
            "result": {"wecomOutcome": "added", "contactId": wecom_stranger},
        }
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={
                "ticket": wc_disc["ticket"],
                "action": "send_friend_request",
                "recipientRef": "ref_wc_1",
                "greeting": "你好",
                "isWecom": True,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            wc_added = await r.json()
        self.assertEqual(wc_added["wecomOutcome"], "added")
        self.assertEqual(wc_added["contact"]["relation"], "friend")
        self.assertFalse(wc_added["contact"]["canAddFriend"])

        # 5) Incoming actionable friend request discovered -> accept_friend_request works & rejects WeCom chatsOnly
        stranger3 = "wxid_incoming_req"
        self.daemon.add_contact(stranger3, "老同学", nickname="老同学", relation="non_contact")
        self.daemon.add_request(
            "req_in_1", stranger3, "老同学", "群里看到你啦",
            direction="incoming", actionable=True, version="v3",
        )
        _, st3_data = await _get_contact(stranger3)
        self.daemon.discovery = {
            "source": "wechat",
            "recipientRef": None,
            "contactId": None,
            "request": self.daemon.requests["req_in_1"],
        }
        async with self.http.post(
            f"{self.base}/contact/u_{stranger3}/data",
            json={"ticket": st3_data["ticket"], "action": "discover_add"},
        ) as r:
            self.assertEqual(r.status, 200)
            in_disc = await r.json()
        self.assertTrue(in_disc["discovery"]["request"]["actionable"])
        self.assertEqual(in_disc["discovery"]["request"]["id"], "req_in_1")

        self.daemon.contacts[stranger3]["relation"] = "friend"
        self.daemon.contact_op = {"id": "ctop", "state": "succeeded", "result": {}}
        async with self.http.post(
            f"{self.base}/contact/u_{stranger3}/data",
            json={"ticket": in_disc["ticket"], "action": "accept_friend_request", "requestId": "req_in_1", "chatsOnly": True},
        ) as r:
            self.assertEqual(r.status, 200)
            acc = await r.json()
        self.assertTrue(acc["ok"])
        self.assertIn("仅聊天", acc["message"])
        self.assertEqual(acc["contact"]["relation"], "friend")
        self.assertFalse(acc["contact"]["canAddFriend"])

        # WeCom incoming request blocks chatsOnly
        self.daemon.add_request(
            "req_wc_in", "7881300066@openim", "企微申请", "你好",
            direction="incoming", actionable=True, version="v1",
        )
        async with self.http.post(
            f"{self.base}/contact/u_{stranger3}/data",
            json={"ticket": acc["ticket"], "action": "accept_friend_request", "requestId": "req_wc_in", "chatsOnly": True},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("企业微信", (await r.json())["error"])

        # 6) HTML smoke check (and confirm no backdrop-filter regression)
        html_src = load_text("contact.html")
        for needle in ("添加到通讯录", "discover_add", "send_friend_request", "accept_friend_request"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)

    async def test_v43_contact_star_and_block_rpc_retry_wecom(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Ordinary friend exposes starred/blocked and supports set_starred / set_blocked + stale retry
        self.daemon.contacts[BOB]["starred"] = False
        self.daemon.contacts[BOB]["blocked"] = False
        self.b.web_app.invalidate_contact(BOB)
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]
        self.assertFalse(data["contact"]["starred"])
        self.assertFalse(data["contact"]["blocked"])
        self.assertTrue(data["contact"]["canStar"])
        self.assertTrue(data["contact"]["canBlock"])

        # Stale version triggers automatic re-read and retry once
        self.daemon.stale_once = True
        self.b.web_app._directory_cache = ({"dummy": True}, time.monotonic())
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_starred", "starred": True},
        ) as r:
            self.assertEqual(r.status, 200)
            st_res = await r.json()
        self.assertTrue(st_res["ok"])
        self.assertTrue(st_res["contact"]["starred"])
        self.assertFalse(st_res["contact"]["marksSyncing"])
        self.assertIsNone(self.b.web_app._directory_cache)  # invalidated directory cache

        # Idempotent call when already starred succeeds without PATCH
        calls_before = len(self.daemon.request_calls)
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": st_res["ticket"], "action": "set_starred", "starred": True},
        ) as r:
            self.assertEqual(r.status, 200)
            noop_res = await r.json()
        self.assertTrue(noop_res["ok"])
        self.assertEqual(len(self.daemon.request_calls), calls_before)

        # Block and unblock ordinary friend
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": noop_res["ticket"], "action": "set_blocked", "blocked": True},
        ) as r:
            self.assertEqual(r.status, 200)
            blk_res = await r.json()
        self.assertTrue(blk_res["contact"]["blocked"])
        self.assertIn("已加入黑名单", blk_res["message"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": blk_res["ticket"], "action": "set_blocked", "blocked": False},
        ) as r:
            self.assertEqual(r.status, 200)
            unblk_res = await r.json()
        self.assertFalse(unblk_res["contact"]["blocked"])
        self.assertIn("已移出黑名单", unblk_res["message"])

        # 3) WeCom friend supports star/block and shows marksSyncing while CGI 806 awaits sync
        self.daemon.contacts[OPENIM]["privacyVersion"] = "wc_v1"
        self.daemon.contacts[OPENIM]["starred"] = False
        self.daemon.contacts[OPENIM]["blocked"] = False
        self.daemon.wecom_marks_async = True
        self.b.web_app.invalidate_contact(OPENIM)
        wc_url = self.b.web_app.contact_link(OPENIM)
        wc_eid = wc_url.split("?startapp=c_", 1)[1]
        async with self.http.post(f"{self.base}/contact/{wc_eid}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            wc_get = await r.json()
        self.assertTrue(wc_get["contact"]["canStar"])
        self.assertTrue(wc_get["contact"]["canBlock"])

        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc_get["ticket"], "action": "set_starred", "starred": True},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_star = await r.json()
        self.assertTrue(wc_star["contact"]["starred"])
        self.assertTrue(wc_star["contact"]["marksSyncing"])
        self.assertIn("等待企业微信同步", wc_star["message"])

        # 4) Non-contact refuses set_starred / set_blocked cleanly with 400
        stranger = "wxid_stranger_mark"
        self.daemon.add_contact(stranger, "陌生人", relation="non_contact", privacyVersion="v1")
        async with self.http.post(
            f"{self.base}/contact/u_{stranger}/data",
            json={"initData": owner_init, "action": "set_blocked", "blocked": True},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("只有微信好友", (await r.json())["error"])

        # 5) contact.html contains star/block UI hooks and keeps CSP/performance invariants
        html_src = load_text("contact.html")
        for needle in ("设为星标朋友", "加入黑名单", "set_starred", "set_blocked", "marksSyncing", "clearDirCaches"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)

    async def test_v43_contact_mini_app_fold_ordinary_and_wecom(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # Ordinary friend: fold requires mute, auto-unpins on fold, auto-unfolds on unmute
        self.daemon.threads[BOB]["folded"] = False
        self.b.web_app.invalidate_contact(BOB)
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            cur = await r.json()
        ticket = cur["ticket"]
        self.assertTrue(cur["contact"]["canFold"])
        self.assertFalse(cur["contact"]["folded"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 409)
            self.assertIn("消息免打扰", (await r.json())["error"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_mute", "muted": True},
        ) as r:
            self.assertEqual(r.status, 200)
            m_res = await r.json()
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": m_res["ticket"], "action": "set_pin", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            p_res = await r.json()
        self.assertTrue(p_res["contact"]["pinned"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": p_res["ticket"], "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 200)
            f_res = await r.json()
        self.assertTrue(f_res["ok"])
        self.assertTrue(f_res["contact"]["folded"])
        self.assertFalse(f_res["contact"]["pinned"])
        self.assertFalse(f_res["contact"]["foldSyncing"])
        self.assertIn("已自动取消置顶", f_res["message"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": f_res["ticket"], "action": "set_mute", "muted": False},
        ) as r:
            self.assertEqual(r.status, 200)
            um_res = await r.json()
        self.assertFalse(um_res["contact"]["muted"])
        self.assertFalse(um_res["contact"]["folded"])
        self.assertIn("已自动取消折叠", um_res["message"])

        # 3) WeCom (@openim): async fold shows foldSyncing; partial wecom_unpin_rejected returns friendly error
        self.daemon.threads[OPENIM].update({"muted": True, "pinned": True, "folded": False})
        self.daemon.wecom_fold_async = True
        self.b.web_app.invalidate_contact(OPENIM)
        wc_eid = self.b.web_app.contact_link(OPENIM).split("?startapp=c_", 1)[1]
        async with self.http.post(f"{self.base}/contact/{wc_eid}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            wc_get = await r.json()
        self.assertTrue(wc_get["contact"]["canFold"])

        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc_get["ticket"], "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_fold = await r.json()
        self.assertTrue(wc_fold["contact"]["folded"])
        self.assertFalse(wc_fold["contact"]["pinned"])
        self.assertTrue(wc_fold["contact"]["foldSyncing"])
        self.assertIn("等待企业微信同步", wc_fold["message"])

        self.daemon.fold_op_override = {
            "state": "failed",
            "result": {"partial": True, "remoteOutcome": "partial", "code": "wecom_unpin_rejected"},
        }
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc_fold["ticket"], "action": "set_fold", "folded": True},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("取消置顶被拒绝", (await r.json())["error"])
        self.daemon.fold_op_override = None
        self.daemon.contact_op = {"id": "ctop", "state": "succeeded"}

        # WeCom stays folded when unmuted
        self.daemon.wecom_fold_async = False
        self.daemon.threads[OPENIM]["folded"] = True
        self.b.web_app.invalidate_contact(OPENIM)
        async with self.http.post(
            f"{self.base}/contact/{wc_eid}/data",
            json={"ticket": wc_fold["ticket"], "action": "set_mute", "muted": False},
        ) as r:
            self.assertEqual(r.status, 200)
            wc_um = await r.json()
        self.assertFalse(wc_um["contact"]["muted"])
        self.assertTrue(wc_um["contact"]["folded"])

        # 4) contact.html contains fold UI hooks and sync polling
        html_src = load_text("contact.html")
        for needle in ("折叠该聊天", "set_fold", "foldSyncing", "canFold"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)

    async def test_contact_and_moments_miniapp_entry_cards_auto_cleanup_after_60s(self):
        self.assertEqual(self.b._panel_notice_ttl, 60.0)
        self.b._panel_notice_ttl = 0.01
        for i, cmd_text in enumerate(("/info", "/contact", "/remark", "/labels", "/moments", "/pyq"), start=901):
            await self.b.on_tg_message(tg_event(-600, i, cmd_text))
            card = self.b.bot.sent[-1]
            self.assertIn(i, self.b.user.deleted, f"cmd should be deleted for {cmd_text}")
            self.assertTrue(card.kwargs.get("silent"), f"entry card should be silent for {cmd_text}")
            await asyncio.wait_for(asyncio.gather(*list(self.b._notice_tasks)), timeout=2.0)
            self.assertIn(card.id, self.b.bot.deleted, f"entry card should auto-delete for {cmd_text}")

    async def test_contact_stable_ticket_avatar_etag_304_and_413_json(self):
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r1:
            self.assertEqual(r1.status, 200)
            d1 = await r1.json()
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data", json={"ticket": d1["ticket"]},
        ) as r2:
            self.assertEqual(r2.status, 200)
            d2 = await r2.json()
        self.assertEqual(d1["ticket"], d2["ticket"])
        self.assertEqual(d1["contact"]["avatarUrl"], d2["contact"]["avatarUrl"])

        av_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{d1['contact']['avatarUrl']}"
        async with self.http.get(av_url) as r_av1:
            self.assertEqual(r_av1.status, 200)
            etag = r_av1.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        async with self.http.get(av_url, headers={"If-None-Match": etag}) as r_av2:
            self.assertEqual(r_av2.status, 304)
            self.assertEqual(r_av2.headers.get("ETag"), etag)

        big = json.dumps({"ticket": d1["ticket"], "pad": "x" * (70 * 1024)}).encode("utf-8")
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data", data=big, headers={"Content-Type": "application/json"},
        ) as r_big:
            self.assertEqual(r_big.status, 413)

    async def test_contact_description_and_remark_image_crud(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/contact/u_{BOB}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            init_data = await r.json()
        ticket = init_data["ticket"]
        self.assertTrue(init_data["contact"]["canEditDescription"])
        self.assertTrue(init_data["contact"]["canEditRemarkImage"])
        self.assertEqual(init_data["contact"]["description"], "")
        self.assertEqual(init_data["contact"]["remarkImageUrl"], "")

        # 1) Set multiline description with stale_contact_privacy auto-retry
        self.daemon.stale_once = True
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_description", "description": "第一行\n第二行备注"},
        ) as r:
            self.assertEqual(r.status, 200)
            d_res = await r.json()
        self.assertTrue(d_res["ok"])
        self.assertEqual(d_res["contact"]["description"], "第一行\n第二行备注")
        self.assertEqual(self.daemon.contacts[BOB]["description"], "第一行\n第二行备注")

        # Oversized description (> 4096 UTF-8 bytes) rejected
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_description", "description": "中" * 1400},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("4096", (await r.json())["error"])

        # Clear description
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_description", "description": ""},
        ) as r:
            self.assertEqual(r.status, 200)
            clr_res = await r.json()
        self.assertEqual(clr_res["contact"]["description"], "")
        self.assertIsNone(self.daemon.contacts[BOB]["description"])

        # Old daemon (< 4.15.0) returns friendly upgrade hint on description
        self.daemon.description_unsupported = True
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "set_description", "description": "hello"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("4.15.0", (await r.json())["error"])
        self.daemon.description_unsupported = False

        # 2) Upload remark image (valid PNG) + GET proxy + delete
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/remark-image",
            data=b"not-an-image",
            headers={"X-Contact-Ticket": ticket, "Content-Type": "application/octet-stream"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("仅支持", (await r.json())["error"])

        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/remark-image",
            data=AVATAR,
            headers={"X-Contact-Ticket": ticket, "Content-Type": "image/png"},
        ) as r:
            self.assertEqual(r.status, 200)
            up_res = await r.json()
        self.assertTrue(up_res["ok"])
        self.assertEqual(up_res["contact"]["remarkImageRevision"], "ri-rev-1")
        ri_url = up_res["contact"]["remarkImageUrl"]
        self.assertIn("/remark-image?ticket=", ri_url)
        self.assertIn("v=ri-rev-1", ri_url)

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{ri_url}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
            etag = r.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{ri_url}",
            headers={"If-None-Match": etag},
        ) as r:
            self.assertEqual(r.status, 304)

        # Delete remark image
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"ticket": ticket, "action": "delete_remark_image"},
        ) as r:
            self.assertEqual(r.status, 200)
            del_res = await r.json()
        self.assertEqual(del_res["contact"]["remarkImageRevision"], "")
        self.assertEqual(del_res["contact"]["remarkImageUrl"], "")

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{ri_url}") as r:
            self.assertEqual(r.status, 404)

        # OpenIM contact cannot edit description or remark image
        wc_eid = self.b.web_app.contact_link(OPENIM).split("?startapp=c_", 1)[1]
        async with self.http.post(f"{self.base}/contact/{wc_eid}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            wc_data = await r.json()
        self.assertFalse(wc_data["contact"]["canEditDescription"])
        self.assertFalse(wc_data["contact"]["canEditRemarkImage"])

        # contact.html includes description & remark image UI hooks
        html_src = load_text("contact.html")
        for needle in ("set_description", "delete_remark_image", "openDescriptionModal", "openRemarkImageModal", "/remark-image"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
