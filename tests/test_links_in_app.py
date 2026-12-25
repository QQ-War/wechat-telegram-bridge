"""Bilibili's embed player and every other link card opening in place inside the Mini App."""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

from bridge import article as A
from bridge import bilibili
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge

BV = "BV1GJ411x7h7"


class BilibiliUrlTests(unittest.TestCase):
    def test_detection(self):
        for good in ("https://b23.tv/AbCd123", "http://bili2233.cn/xYz9", f"https://www.bilibili.com/video/{BV}/",
                     f"https://m.bilibili.com/video/{BV}?p=2", "https://www.bilibili.com/video/av80433022",
                     f"https://www.bilibili.com/s/video/{BV}"):
            self.assertTrue(bilibili.is_video_url(good), good)
        for bad in ("https://b23.tv/", "https://live.bilibili.com/123", "https://space.bilibili.com/1",
                    "https://www.bilibili.com/bangumi/play/ep1", f"https://evil.com/video/{BV}",
                    f"https://bilibili.com.evil.com/video/{BV}", "https://b23.tv/a/b", None):
            self.assertFalse(bilibili.is_video_url(bad), bad)
        self.assertEqual(bilibili.video_ref(f"https://m.bilibili.com/video/{BV}?p=3&share_source=x"), (BV, 3))
        self.assertEqual(bilibili.video_ref(f"https://www.bilibili.com/video/{BV}?p=abc"), (BV, 1))
        self.assertEqual(bilibili.video_ref("https://www.bilibili.com/video/AV80433022"), ("av80433022", 1))

    def test_player(self):
        self.assertEqual(bilibili.player_url(BV, 2), "https://player.bilibili.com/player.html?bvid="
                         f"{BV}&p=2&autoplay=0&danmaku=0&high_quality=1")
        self.assertIn("?aid=80433022&", bilibili.player_url("av80433022"))
        with self.assertRaises(ValueError):
            bilibili.player_url('BV1"><script>x')
        page = bilibili.render_player(bilibili.article_for(BV, 2), nonce="N")
        self.assertIn(f'var target = "https://player.bilibili.com/player.html?bvid={BV}&p=2&', page)
        self.assertNotIn("<iframe", page)
        self.assertIn("<title>哔哩哔哩视频</title>", page)


class BilibiliFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_links(self):
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.host != "b23.tv":
                raise AssertionError(f"video pages must not be downloaded: {req.url}")
            target = {"/vid1": f"https://www.bilibili.com/video/{BV}?p=2&share_source=copy&vd_source=abc",
                      "/live1": "https://live.bilibili.com/21452505?broadcast_type=0",
                      "/away1": "https://evil.example/"}.get(req.url.path)
            return httpx.Response(302, headers={"location": target}) if target else httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            art = await A.fetch_article("https://b23.tv/vid1", client)
            self.assertEqual(art.url, f"https://www.bilibili.com/video/{BV}?p=2")  # tracking dropped
            for path, code in (("live1", "bili_not_video"), ("away1", "bili_off_host"), ("dead1", "bili_http_404")):
                with self.assertRaises(A.ArticleError) as cm:
                    await A.fetch_article(f"https://b23.tv/{path}", client)
                self.assertEqual((cm.exception.code, cm.exception.fallback_original), (code, True), path)


class MiniAppWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import aiohttp
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="t"), TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
                     BridgeConfig(web_app_name="app",
                                  web_app_url="http://127.0.0.1/wxcall", web_app_listen="127.0.0.1:0"),
                     Path(self.tmp.name) / "config.toml")
        self.b = Bridge(cfg, user_client=None, bot_client=None)
        self.b._create_interval_seconds = 0.0
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.web = self.b.web_app
        await self.web.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.web.bound_port}/wxcall"

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.tmp.cleanup()

    async def _get(self, link: str) -> tuple[str, str]:
        aid = link.rsplit("r_", 1)[1]
        async with self.http.get(f"{self.base}/read/{aid}") as r:
            self.assertEqual(r.status, 200)
            return await r.text(), r.headers["Content-Security-Policy"]

    async def test_bilibili_player(self):
        calls = []

        async def fake_fetch(url):
            calls.append(url)
            return bilibili.article_for(BV)

        with mock.patch.object(A, "fetch_article", side_effect=fake_fetch):
            link = self.web.article_link("https://b23.tv/vid1")
            for _ in range(100):  # resolved ahead of time, like the other share links
                if calls:
                    break
                await asyncio.sleep(0.01)
            page, csp = await self._get(link)
        self.assertEqual(calls, ["https://b23.tv/vid1"])
        self.assertIn(f"https://player.bilibili.com/player.html?bvid={BV}", page)
        self.assertIn("frame-src 'none';", csp)

    async def test_other_links_open_in_place_without_fetching(self):
        url = "http://example.com/a?b=1&c=<x>#top"
        with mock.patch.object(A, "fetch_article", side_effect=AssertionError("must not fetch")):
            link = self.web.article_link(url)
            await asyncio.sleep(0.05)
            page, csp = await self._get(link)
        self.assertIn("location.replace", page)
        self.assertIn(json.dumps(url).replace("<", "\\u003c").replace(">", "\\u003e"), page)
        self.assertNotIn("<x>", page)
        self.assertIn(">立即打开</a>", page)
        self.assertNotIn("重试", page)
        self.assertIn("frame-src 'none';", csp)

    def test_what_stays_out(self):
        for url in ("https://t.me/c/1/2", "https://telegram.org/blog", "ftp://x.com/", "https://a.com/x y",
                    "https://a.com/" + "x" * 5000, None):
            self.assertIsNone(self.web.article_link(url), url)
        self.assertEqual(self.web.reader_kind("https://b23.tv/vid1"), "fetch")
        self.assertTrue(re.fullmatch(r"https://t\.me/mybot/app\?startapp=r_\w{16}",
                                     self.web.article_link("https://github.com/x/y") or ""))

    async def test_reader_page_url_and_back_navigation_without_eager_prefetch(self):
        from bridge.webapp.reader import extract_inline_urls, extract_markdown_urls

        oa_url = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=100&idx=1&sn=abc"
        plain_url = "https://example.com/article/1"
        bili_url = "https://b23.tv/vid1"
        dy_url = "https://v.douyin.com/AbCd123/"
        xhs_url = "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
        tg_url = "https://t.me/mychannel/42"

        # 1) With back=True (Moments / Favorites / History):
        #    - Same-origin reader URLs (Xiaohongshu) emit `/read/{aid}?back=1` (native BackButton returns cleanly).
        #    - Cross-origin redirect/player targets (OA, plain web, Bilibili, Douyin) emit the `t.me/<bot>/<app>?startapp=r_<aid>`
        #      Mini App deep link (without eager prefetch) so callers launch them inside Telegram via `web_app_open_tg_link`
        #      instead of jumping to an external browser, while keeping the caller Mini App open underneath.
        #    - Telegram-native links (`t.me/...`) return "".
        with mock.patch.object(A, "fetch_article", side_effect=AssertionError("must not eagerly prefetch")):
            oa_back = self.web.reader_page_url(oa_url, back=True)
            plain_back = self.web.reader_page_url(plain_url, back=True)
            bili_back = self.web.reader_page_url(bili_url, back=True)
            dy_back = self.web.reader_page_url(dy_url, back=True)
            self.assertEqual(self.web.reader_page_url(tg_url, back=True), "")
            xhs_path = self.web.reader_page_url(xhs_url, back=True)
            # Non-back reader_page_url & chat article_link keep all redirect/player targets unchanged
            oa_direct = self.web.reader_page_url(oa_url, back=False)
            bili_direct = self.web.reader_page_url(bili_url, back=False)
            self.assertIsNotNone(self.web.article_link(oa_url))
            await asyncio.sleep(0.05)

        tg_reader_re = r"https://t\.me/mybot/app\?startapp=r_[A-Za-z0-9]{16}"
        self.assertTrue(re.fullmatch(tg_reader_re, oa_back), oa_back)
        self.assertTrue(re.fullmatch(tg_reader_re, plain_back), plain_back)
        self.assertTrue(re.fullmatch(tg_reader_re, bili_back), bili_back)
        self.assertTrue(re.fullmatch(tg_reader_re, dy_back), dy_back)
        self.assertTrue(re.fullmatch(r"/wxcall/read/[A-Za-z0-9]{16}\?back=1", xhs_path), xhs_path)
        self.assertTrue(re.fullmatch(r"/wxcall/read/[A-Za-z0-9]{16}", oa_direct), oa_direct)
        self.assertTrue(re.fullmatch(r"/wxcall/read/[A-Za-z0-9]{16}", bili_direct), bili_direct)

        # 2) Opening the emitted OA `startapp=r_<aid>` deep link serves redirect.html (upgrades mp.weixin.qq.com to https)
        oa_start = oa_back.rsplit("startapp=", 1)[1]
        async with self.http.get(f"{self.base}/?tgWebAppStartParam={oa_start}") as r:
            self.assertEqual(r.status, 200)
            oa_page = await r.text()
        self.assertIn("location.replace", oa_page)
        self.assertIn("mp\\.weixin\\.qq\\.com", oa_page)

        # 3) Opening the emitted Bilibili `startapp=r_<aid>` deep link serves player.html
        bili_start = bili_back.rsplit("startapp=", 1)[1]
        with mock.patch.object(A, "fetch_article", side_effect=mock.AsyncMock(return_value=bilibili.article_for(BV))):
            async with self.http.get(f"{self.base}/?tgWebAppStartParam={bili_start}") as r:
                self.assertEqual(r.status, 200)
                player_page = await r.text()
        self.assertIn(f"https://player.bilibili.com/player.html?bvid={BV}", player_page)

        # 4) Opening Xiaohongshu ?back=1 preserves &back=1 in retry_url, binds native BackButton,
        #    and keeps fallback_original on same-origin reader.html (opening original via web_app_open_link)
        #    instead of hijacking the Mini App cross-origin.
        err_hard = A.ArticleError("暂时无法加载", code="network", fallback_original=False)
        with mock.patch.object(A, "fetch_article", side_effect=mock.AsyncMock(return_value=err_hard)):
            async with self.http.get(f"http://127.0.0.1:{self.web.bound_port}{xhs_path}") as r:
                self.assertEqual(r.status, 502)
                err_page = await r.text()
        self.assertIn("?retry=1&amp;back=1", err_page)
        self.assertIn("back_button_pressed", err_page)
        self.assertIn("web_app_open_link", err_page)

        xhs_fb_url = "https://www.xiaohongshu.com/explore/77112233445566778899aabb"
        xhs_fb_path = self.web.reader_page_url(xhs_fb_url, back=True)
        err_fallback = A.ArticleError("需登录查看原文", code="xhs_blocked", fallback_original=True)
        with mock.patch.object(A, "fetch_article", side_effect=mock.AsyncMock(return_value=err_fallback)):
            async with self.http.get(f"http://127.0.0.1:{self.web.bound_port}{xhs_fb_path}") as r:
                self.assertEqual(r.status, 200)
                fb_back_page = await r.text()
            self.assertIn("back_button_pressed", fb_back_page)
            self.assertNotIn("window.location.replace", fb_back_page)
            # Without ?back=1 (chat card), fallback_original still redirects in place
            xhs_direct = xhs_fb_path.split("?", 1)[0]
            async with self.http.get(f"http://127.0.0.1:{self.web.bound_port}{xhs_direct}") as r:
                self.assertEqual(r.status, 200)
                fb_direct_page = await r.text()
            self.assertIn("window.location.replace", fb_direct_page)

        # 5) Respects missing app_name
        orig_app_name = self.web.app_name
        self.web.app_name = ""
        try:
            # Without a configured BotFather Mini App short name, cross-origin links fall back to ""
            self.assertEqual(self.web.reader_page_url(oa_url, back=True), "")
            self.assertEqual(self.web.reader_page_url(bili_url, back=True), "")
            self.assertTrue(self.web.reader_page_url(xhs_url, back=True).endswith("?back=1"))
        finally:
            self.web.app_name = orig_app_name

        # 6) Inline & Markdown URL extractors match frontend boundary rules; back=True maps same-origin and t.me deep links
        self.assertEqual(
            extract_inline_urls("看这篇 https://mp.weixin.qq.com/s/abc123，还有 (https://example.com/x)."),
            ["https://mp.weixin.qq.com/s/abc123", "https://example.com/x"],
        )
        self.assertEqual(
            extract_markdown_urls("参考 [文章](https://mp.weixin.qq.com/s/md1) 和 [TG](https://t.me/demo)"),
            ["https://mp.weixin.qq.com/s/md1", "https://t.me/demo"],
        )
        mapped = self.web.reader_links_for_urls(
            [oa_url, bili_url, dy_url, xhs_url, tg_url], back=True,
        )
        self.assertEqual(set(mapped.keys()), {oa_url, bili_url, dy_url, xhs_url})
        self.assertTrue(re.fullmatch(tg_reader_re, mapped[oa_url]))
        self.assertTrue(re.fullmatch(tg_reader_re, mapped[bili_url]))
        self.assertTrue(re.fullmatch(tg_reader_re, mapped[dy_url]))
        self.assertTrue(mapped[xhs_url].endswith("?back=1"))
        self.assertNotIn(tg_url, mapped)


if __name__ == "__main__":
    unittest.main()
