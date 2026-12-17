"""Tests for the Personal Profile (Me / 我) Mini App, WeChatClient profile APIs, and /me & /myqr commands."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote, urlencode

import aiohttp
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.webapp import WebApp
from bridge.webapp.auth import make_me_sig
from bridge.webapp.me import _halfwidth_units, _sniff_profile_image_mime, _validate_profile_patch
from bridge.wechat import WeChatClient, WeChatError
from tests.fakes import ACC, AVATAR, OWNER, FakeBot, FakeDaemon, FakeUser

BOT_TOKEN = "123456:TEST_BOT_TOKEN"


def _signed_init_data(user_id: int, bot_token: str = BOT_TOKEN, *, auth_date: int | None = None) -> str:
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Me"}, separators=(",", ":")),
    }
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def _btn_url(btn) -> str | None:
    return getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", None)


class OwnProfileWriteClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.daemon = FakeDaemon()
        self.daemon.self_wxid = "wxid_me_410"
        self.wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await self.wx.http.aclose()
        self.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )

    async def asyncTearDown(self):
        await self.wx.http.aclose()

    async def test_update_own_profile_patch_fields_and_gender_error(self):
        updated = await self.wx.update_own_profile(
            nickname="林清浅",
            gender="female",
            region={"country": "CN", "province": "广东", "city": "深圳"},
            signature="晚风吹过山海",
            pat_suffix="的肩膀",
        )
        self.assertEqual(updated["nickname"], "林清浅")
        self.assertEqual(updated["gender"], "female")
        self.assertEqual(updated["region"], {"country": "CN", "province": "广东", "city": "深圳"})
        self.assertEqual(updated["signature"], "晚风吹过山海")
        self.assertEqual(updated["patSuffix"], "的肩膀")
        self.assertEqual(updated["patSuffixVersion"], 1)
        self.assertEqual(
            self.daemon.own_profile_patches[-1],
            {
                "nickname": "林清浅",
                "gender": "female",
                "region": {"country": "CN", "province": "广东", "city": "深圳"},
                "signature": "晚风吹过山海",
                "patSuffix": "的肩膀",
            },
        )

        # Clearing gender once set returns 400 gender_cannot_be_cleared
        with self.assertRaises(WeChatError) as ctx:
            await self.wx.update_own_profile(gender="unspecified")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "gender_cannot_be_cleared")

    async def test_upload_own_avatar_preserves_png_content_type(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"png-avatar-data"
        updated = await self.wx.upload_own_avatar(png_bytes, content_type="image/png")
        self.assertTrue(updated["avatarAvailable"])
        self.assertEqual(updated["avatarRevision"], "av-rev-1")
        self.assertEqual(self.daemon.own_avatar_uploads, [(png_bytes, "image/png")])

    async def test_own_qr_code_styles_footer_decoding_and_reset(self):
        raw1, mime1, url1, footer1 = await self.wx.own_qr_code(style="classic")
        self.assertEqual(raw1, AVATAR)
        self.assertEqual(mime1, "image/png")
        self.assertEqual(url1, "https://u.wechat.com/qr-classic-v1")
        self.assertEqual(footer1, "扫一扫上面的二维码图案，加我为朋友。")

        raw2, mime2, url2, footer2 = await self.wx.own_qr_code(style="colorful")
        self.assertEqual(raw2, AVATAR)
        self.assertEqual(mime2, "image/png")
        self.assertEqual(url2, "https://u.wechat.com/qr-colorful-v1")
        self.assertEqual(footer2, "扫一扫上面的二维码图案，加我为朋友。")

        raw3, mime3, url3, footer3 = await self.wx.reset_own_qr_code(style="colorful")
        self.assertEqual(raw3, AVATAR)
        self.assertEqual(mime3, "image/png")
        self.assertEqual(url3, "https://u.wechat.com/qr-colorful-v2")
        self.assertEqual(footer3, "扫一扫上面的二维码图案，加我为朋友。")
        self.assertEqual(
            self.daemon.own_qr_requests,
            [("GET", "classic"), ("GET", "colorful"), ("POST", "colorful")],
        )


class MeValidationHelperTests(unittest.TestCase):
    def test_halfwidth_units_and_image_sniffing(self):
        self.assertEqual(_halfwidth_units("hello"), 5)
        self.assertEqual(_halfwidth_units("你好世界"), 8)
        self.assertEqual(_halfwidth_units("Hi你好"), 6)
        self.assertEqual(_sniff_profile_image_mime(b"\x89PNG\r\n\x1a\nxxxx"), "image/png")
        self.assertEqual(_sniff_profile_image_mime(b"\xff\xd8\xff\xe0xxxx"), "image/jpeg")
        self.assertEqual(_sniff_profile_image_mime(b"GIF89axxxx"), "image/gif")
        self.assertEqual(_sniff_profile_image_mime(b"RIFF1234WEBPxxxx"), "image/webp")
        self.assertIsNone(_sniff_profile_image_mime(b"<html>not an image</html>"))

    def test_validate_profile_patch_constraints(self):
        self.assertIn("没有需要修改", _validate_profile_patch({})[1])
        self.assertIn("昵称不能为空", _validate_profile_patch({"nickname": "   "})[1])
        self.assertIn("64 字节", _validate_profile_patch({"nickname": "名" * 22})[1])
        self.assertIn("性别参数无效", _validate_profile_patch({"gender": "other"})[1])
        self.assertIn("地区参数格式无效", _validate_profile_patch({"region": "深圳"})[1])
        self.assertIn("个性签名最多", _validate_profile_patch({"signature": "汉" * 31})[1])
        self.assertEqual(_validate_profile_patch({"signature": "汉" * 30})[1], "")
        self.assertEqual(_validate_profile_patch({"signature": "a" * 60})[1], "")
        self.assertIn("拍一拍后缀不能超过", _validate_profile_patch({"patSuffix": "的" * 6})[1])
        self.assertEqual(_validate_profile_patch({"patSuffix": ""})[0], {"pat_suffix": ""})

    def test_me_html_javascript_syntax_valid(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = Path("bridge/web/me.html").read_text("utf-8")
        match = re.search(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertIsNotNone(match)
        code = match.group(1).replace("__CFG__", '{"base":"","eid":"self","sig":"s"}')
        fd, tmp_path = tempfile.mkstemp(suffix=".js")
        os.close(fd)
        try:
            Path(tmp_path).write_text(code, "utf-8")
            proc = subprocess.run([node, "--check", tmp_path], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        finally:
            os.unlink(tmp_path)


class MeMiniAppServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.self_wxid = "wxid_me_410"
        self.daemon.own_profile_override = {
            "alias": "lin_qingqian",
            "nickname": "林清浅",
            "gender": "female",
            "region": {"country": "CN", "province": "广东", "city": "深圳"},
            "signature": "晚风吹过山海 [微笑]",
            "patSuffix": "的肩膀",
            "patSuffixVersion": 2,
        }
        self.daemon.own_avatar = (AVATAR, "image/png")
        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token=BOT_TOKEN),
            bridge=BridgeConfig(
                data_dir=self.tmp.name,
                mode="groups",
                sync_avatar=False,
                web_app_url="https://bridge.example",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=OWNER)
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.wa = WebApp(self.b, "https://bridge.example", "127.0.0.1:0", "app")
        self.b.web_app = self.wa
        await self.wa.start()
        self.base = f"http://127.0.0.1:{self.wa.bound_port}"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.wa.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_me_shell_startapp_dispatch_and_auth_guards(self):
        # 1) Direct /me/self shell + CSP
        sig = make_me_sig("self", BOT_TOKEN)
        async with self.http.get(f"{self.base}/me/self?sig={sig}") as r:
            self.assertEqual(r.status, 200)
            csp = r.headers.get("Content-Security-Policy", "")
            self.assertIn("img-src 'self' data: blob:", csp)
            html = await r.text()
        self.assertIn("<title>个人资料</title>", html)
        self.assertIn(f'"sig": "{sig}"', html)

        # 2) startapp=u_self dispatches to the Me shell
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=u_self") as r:
            self.assertEqual(r.status, 200)
            html2 = await r.text()
        self.assertIn("<title>个人资料</title>", html2)
        self.assertIn('"eid": "self"', html2)

        # 3) Missing auth -> 403; wrong Telegram user -> 403; unknown eid -> 404
        async with self.http.post(f"{self.base}/me/self/data", json={}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/me/self/data",
            json={"initData": _signed_init_data(OWNER + 999)},
        ) as r:
            self.assertEqual(r.status, 403)
            self.assertIn("本人", (await r.json())["error"])
        async with self.http.post(f"{self.base}/me/other/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 404)

    async def test_me_data_read_refresh_patch_and_error_handling(self):
        init_data = _signed_init_data(OWNER)
        async with self.http.post(f"{self.base}/me/self/data", json={"initData": init_data}) as r:
            self.assertEqual(r.status, 200)
            body = await r.json()
        self.assertTrue(body["ok"])
        ticket = body["ticket"]
        self.assertTrue(ticket)
        prof = body["profile"]
        self.assertEqual(prof["username"], "wxid_me_410")
        self.assertEqual(prof["alias"], "lin_qingqian")
        self.assertEqual(prof["nickname"], "林清浅")
        self.assertEqual(prof["gender"], "female")
        self.assertEqual(prof["region"], {"country": "CN", "province": "广东", "city": "深圳"})
        self.assertEqual(prof["regionDisplay"], "中国大陆 · 广东 · 深圳")
        self.assertIn("🙂", prof["signatureRendered"])
        self.assertEqual(prof["patSuffix"], "的肩膀")
        self.assertTrue(prof["avatarUrl"].startswith("/me/self/avatar?ticket="))
        self.assertEqual(prof["coverUrl"], "")
        self.assertIn("startapp=m_a_wxid_me_410", prof["momentsUrl"])

        # Refresh forwards ?refresh=true
        async with self.http.post(
            f"{self.base}/me/self/data", json={"ticket": ticket, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.daemon.profile_requests[-1], {"refresh": "true"})

        # Patch updates profile and clears cached contact/name
        self.b.names[("wxid_me_410", "wxid_me_410")] = "旧名字"
        async with self.http.post(
            f"{self.base}/me/self/data",
            json={
                "ticket": ticket,
                "action": "patch",
                "fields": {
                    "nickname": "清浅新昵称",
                    "signature": "海风轻拂",
                    "patSuffix": "的小脑袋",
                    "region": {"country": "CN", "province": "福建", "city": "厦门"},
                },
            },
        ) as r:
            self.assertEqual(r.status, 200)
            patched = await r.json()
        self.assertEqual(patched["profile"]["nickname"], "清浅新昵称")
        self.assertEqual(patched["profile"]["signature"], "海风轻拂")
        self.assertEqual(patched["profile"]["patSuffix"], "的小脑袋")
        self.assertEqual(patched["profile"]["region"]["city"], "厦门")
        self.assertEqual(patched["profile"]["regionDisplay"], "中国大陆 · 福建 · 厦门")
        self.assertNotIn(("wxid_me_410", "wxid_me_410"), self.b.names)

        # Standard WeChat wire codes (English/ISO) return Chinese regionDisplay while keeping raw codes
        async with self.http.post(
            f"{self.base}/me/self/data",
            json={
                "ticket": ticket,
                "action": "patch",
                "fields": {"region": {"country": "CN", "province": "Guangdong", "city": "Guangzhou"}},
            },
        ) as r:
            self.assertEqual(r.status, 200)
            patched_en = await r.json()
        self.assertEqual(
            patched_en["profile"]["region"],
            {"country": "CN", "province": "Guangdong", "city": "Guangzhou"},
        )
        self.assertEqual(patched_en["profile"]["regionDisplay"], "中国大陆 · 广东 · 广州")

        # GET /me/regions.json returns compact mmregioncode tree with ETag and 304 support
        async with self.http.get(f"{self.base}/me/regions.json") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("application/json", r.headers.get("Content-Type", ""))
            reg_etag = r.headers.get("ETag", "")
            self.assertTrue(reg_etag.startswith('"') and reg_etag.endswith('"'))
            tree = await r.json()
        self.assertEqual([n[0] for n in tree[:4]], ["CN", "HK", "MO", "TW"])
        async with self.http.get(
            f"{self.base}/me/regions.json", headers={"If-None-Match": reg_etag},
        ) as r304:
            self.assertEqual(r304.status, 304)

        # Validation error (empty nickname) -> 400
        async with self.http.post(
            f"{self.base}/me/self/data",
            json={"ticket": ticket, "action": "patch", "fields": {"nickname": "  "}},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("昵称不能为空", (await r.json())["error"])

        # Upstream gender_cannot_be_cleared -> 400 localized message
        async with self.http.post(
            f"{self.base}/me/self/data",
            json={"ticket": ticket, "action": "patch", "fields": {"gender": "unspecified"}},
        ) as r:
            self.assertEqual(r.status, 400)
            err_body = await r.json()
        self.assertEqual(err_body["code"], "gender_cannot_be_cleared")
        self.assertIn("不支持将已设置的性别清空", err_body["error"])

    async def test_me_avatar_and_cover_get_upload_and_validation(self):
        sig = make_me_sig("self", BOT_TOKEN)
        async with self.http.post(f"{self.base}/me/self/data", json={"sig": sig}) as r:
            data = await r.json()
        ticket = data["ticket"]
        # Signed in-app nav gives direct signed momentsUrl with back=1
        self.assertIn("/moments/a_wxid_me_410?sig=", data["profile"]["momentsUrl"])
        self.assertIn("&back=1", data["profile"]["momentsUrl"])

        # GET avatar without ticket -> 403; with ticket -> 200
        async with self.http.get(f"{self.base}/me/self/avatar") as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(f"{self.base}{data['profile']['avatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "image/png")
            self.assertEqual(await r.read(), AVATAR)

        # POST avatar: rejects invalid magic bytes (400) and >10 MiB (413)
        async with self.http.post(
            f"{self.base}/me/self/avatar",
            headers={"X-Me-Ticket": ticket},
            data=b"not-an-image",
        ) as r:
            self.assertEqual(r.status, 400)
        with patch("bridge.webapp.me._ME_IMAGE_MAX_BYTES", 16):
            async with self.http.post(
                f"{self.base}/me/self/avatar",
                headers={"X-Me-Ticket": ticket},
                data=b"\x89PNG\r\n\x1a\n" + b"0" * 32,
            ) as r:
                self.assertEqual(r.status, 413)

        # POST valid PNG avatar preserves PNG mime, evicts own avatar cache, bumps revision
        new_png = b"\x89PNG\r\n\x1a\n" + b"brand-new-avatar-payload"
        async with self.http.post(
            f"{self.base}/me/self/avatar",
            headers={"X-Me-Ticket": ticket},
            data=new_png,
        ) as r:
            self.assertEqual(r.status, 200)
            av_res = await r.json()
        self.assertEqual(self.daemon.own_avatar_uploads[-1], (new_png, "image/png"))
        self.assertEqual(av_res["profile"]["avatarRevision"], "av-rev-1")
        self.assertIn("v=av-rev-1", av_res["profile"]["avatarUrl"])

        # Cover not set -> 404
        async with self.http.get(f"{self.base}/me/self/cover?ticket={ticket}") as r:
            self.assertEqual(r.status, 404)

        # Invalid cover offset -> 400
        new_jpg = b"\xff\xd8\xff\xe0" + b"brand-new-cover"
        async with self.http.post(
            f"{self.base}/me/self/cover?offset=1.5",
            headers={"X-Me-Ticket": ticket},
            data=new_jpg,
        ) as r:
            self.assertEqual(r.status, 400)

        # Valid cover upload -> 200 and GET cover serves uploaded JPEG
        async with self.http.post(
            f"{self.base}/me/self/cover?offset=-0.25",
            headers={"X-Me-Ticket": ticket},
            data=new_jpg,
        ) as r:
            self.assertEqual(r.status, 200)
            cov_res = await r.json()
        self.assertTrue(cov_res["profile"]["coverAvailable"])
        self.assertEqual(cov_res["profile"]["coverOffset"], -2500)
        self.assertEqual(self.daemon.cover_uploads[-1], (new_jpg, "image/jpeg", "-0.25"))

        async with self.http.get(f"{self.base}{cov_res['profile']['coverUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "image/jpeg")
            self.assertEqual(await r.read(), new_jpg)

    async def test_me_qr_fetch_styles_and_reset(self):
        sig = make_me_sig("self", BOT_TOKEN)
        async with self.http.post(f"{self.base}/me/self/data", json={"sig": sig}) as r:
            ticket = (await r.json())["ticket"]

        # Invalid style -> 400
        async with self.http.get(f"{self.base}/me/self/qr?style=neon", headers={"X-Me-Ticket": ticket}) as r:
            self.assertEqual(r.status, 400)

        # Classic QR
        async with self.http.get(f"{self.base}/me/self/qr?style=classic", headers={"X-Me-Ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["X-Qr-Code-Url"], "https://u.wechat.com/qr-classic-v1")
            self.assertEqual(unquote(r.headers["X-Qr-Code-Footer"]), "扫一扫上面的二维码图案，加我为朋友。")
            self.assertEqual(await r.read(), AVATAR)

        # Reset QR (colorful) increments QR version
        async with self.http.post(
            f"{self.base}/me/self/qr/reset?style=colorful",
            headers={"X-Me-Ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["X-Qr-Code-Url"], "https://u.wechat.com/qr-colorful-v2")
            self.assertEqual(unquote(r.headers["X-Qr-Code-Footer"]), "扫一扫上面的二维码图案，加我为朋友。")
            self.assertEqual(await r.read(), AVATAR)

    async def test_me_auth_future_skew_falsy_owner_gzip_and_etag_304(self):
        from bridge.webapp.auth import verify_init_data

        # 1) verify_init_data rejects future auth_date skew > 60s
        now = int(time.time())
        future_init = _signed_init_data(OWNER, auth_date=now + 120)
        self.assertIsNone(verify_init_data(future_init, BOT_TOKEN, now=float(now)))
        within_skew = _signed_init_data(OWNER, auth_date=now + 30)
        self.assertEqual(verify_init_data(within_skew, BOT_TOKEN, now=float(now)), OWNER)

        # 2) Falsy owner_id rejects initData authentication
        saved_owner = self.b.owner_id
        self.b.owner_id = 0
        try:
            async with self.http.post(
                f"{self.base}/me/self/data", json={"initData": _signed_init_data(OWNER)},
            ) as r:
                self.assertEqual(r.status, 403)
        finally:
            self.b.owner_id = saved_owner

        # 3) Gzip middleware compresses /me/self HTML and CSP includes frame-ancestors
        async with self.http.get(f"{self.base}/me/self", headers={"Accept-Encoding": "gzip"}) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Encoding"), "gzip")
            self.assertIn("frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;",
                          r.headers.get("Content-Security-Policy", ""))

        # 4) /me/self/avatar and /me/self/cover return strong ETag and 304 Not Modified on If-None-Match
        self.daemon.own_cover = (AVATAR, "image/png")
        self.daemon.own_profile_override["cover"] = {"available": True, "offset": 0, "revision": "cov-etag-1"}
        self.b.web_app._own_cover_cache = None
        async with self.http.post(
            f"{self.base}/me/self/data", json={"initData": _signed_init_data(OWNER), "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertTrue(data["profile"]["avatarUrl"])
        self.assertTrue(data["profile"]["coverUrl"])
        for rel in (data["profile"]["avatarUrl"], data["profile"]["coverUrl"]):
            url = f"http://127.0.0.1:{self.b.web_app.bound_port}{rel}"
            async with self.http.get(url) as r1:
                self.assertEqual(r1.status, 200)
                etag = r1.headers.get("ETag", "")
                self.assertTrue(etag.startswith('"') and etag.endswith('"'))
            async with self.http.get(url, headers={"If-None-Match": etag}) as r2:
                self.assertEqual(r2.status, 304)
                self.assertEqual(r2.headers.get("ETag"), etag)


class MeBotCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.self_wxid = "wxid_me_410"
        self.daemon.own_profile_override = {
            "alias": "lin_qingqian",
            "nickname": "林清浅",
            "gender": "female",
            "region": {"country": "CN", "province": "广东", "city": "深圳"},
            "signature": "晚风吹过山海",
            "patSuffix": "的肩膀",
        }
        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token=BOT_TOKEN),
            bridge=BridgeConfig(data_dir=self.tmp.name, mode="groups", sync_avatar=False),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=OWNER)
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True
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

    async def _run_cmd(self, raw_text: str):
        replies: list[tuple[str, dict]] = []

        async def _reply(text, **kw):
            replies.append((text, kw))

        await self.b.on_bot_command(SimpleNamespace(raw_text=raw_text, reply=_reply))
        return replies

    async def test_me_command_with_and_without_webapp_and_qr_shortcuts(self):
        # 1) Signed out -> prompts login
        self.b.wx_ready = False
        r_out = await self._run_cmd("/me")
        self.assertIn("微信尚未登录", r_out[-1][0])
        self.b.wx_ready = True

        # 2) Without web_app -> text summary with profile fields
        r_txt = await self._run_cmd("/me")
        text = r_txt[-1][0]
        self.assertIn("林清浅", text)
        self.assertIn("lin_qingqian", text)
        self.assertIn("性别：女", text)
        self.assertIn("中国大陆 · 广东 · 深圳", text)
        self.assertIn("晚风吹过山海", text)
        self.assertIn("的肩膀", text)

        # 3) With web_app -> Mini App URL button
        wa = WebApp(self.b, "https://bridge.example", "127.0.0.1:0", "app")
        self.b.web_app = wa
        try:
            r_wa = await self._run_cmd("/me")
            btns = r_wa[-1][1]["buttons"]
            self.assertEqual(btns[0][0].text, "👤 个人资料（我）")
            self.assertEqual(_btn_url(btns[0][0]), "https://t.me/mybot/app?startapp=u_self")
        finally:
            self.b.web_app = None

        # 4) /me qr and /myqr send QR image bytes + footer caption
        r_qr = await self._run_cmd("/me qr colorful")
        cap, kw = r_qr[-1]
        self.assertIn("我的微信二维码", cap)
        self.assertIn("扫一扫上面的二维码图案", cap)
        self.assertEqual(kw["file"].getvalue(), AVATAR)
        self.assertEqual(self.daemon.own_qr_requests[-1], ("GET", "colorful"))

        r_myqr = await self._run_cmd("/myqr")
        self.assertEqual(r_myqr[-1][1]["file"].getvalue(), AVATAR)
        self.assertEqual(self.daemon.own_qr_requests[-1], ("GET", "classic"))


if __name__ == "__main__":
    unittest.main()
