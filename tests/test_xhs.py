"""Xiaohongshu notes in the built-in reader: URL detection, note parsing, fetching and the Mini App wiring."""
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
from bridge import xhs
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge

NOTE_ID = "600000000000000000000001"
NOTE_URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=TOK=&xsec_source=app_share"
SHARE_URL = "http://xhslink.com/o/AbC123xyz"


def _page(note: dict | None, *, desktop: bool = False) -> str:
    if note is None:
        state = {"noteData": {"data": {}}}
    elif desktop:
        state = {"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}}
    else:
        state = {"noteData": {"data": {"noteData": note}}}
    raw = json.dumps(state, ensure_ascii=False).replace('"__UNDEF__"', "undefined")
    return f"<html><head><script>window.__INITIAL_STATE__={raw}</script></head><body></body></html>"


VIDEO_NOTE = {
    "noteId": NOTE_ID, "type": "video", "title": "", "time": 1795099128000,
    "desc": "周末公园散步记录#城市漫步[话题]# #周末日常[话题]# 好看[笑哭R]\n第二行 <b>",
    "user": {"nickName": "示例博主"},
    "imageList": [{"fileId": "1040g008cover", "width": 1920, "height": 1080,
                   "url": "http://sns-webpic-qc.xhscdn.com/202611212045/sig/1040g008cover!h5_1080jpg"}],
    "video": {
        "image": {"thumbnailFileid": "frame/110/0/sprite.webp"},
        "media": {"stream": {
            "h264": [{"width": 1280, "height": 720,
                      "masterUrl": "http://sns-video-v2.xhscdn.com/stream/v.mp4?sign=abc&t=1",
                      "backupUrls": ["http://sns-bak-v1.xhscdn.com/stream/v.mp4",
                                     "http://evil.example/stream/v.mp4"]}],
            "h265": [{"masterUrl": "http://sns-video-v2.xhscdn.com/stream/v265.mp4?sign=x",
                      "backupUrls": ["http://sns-bak-v1.xhscdn.com/stream/v.mp4"]}],
        }},
    },
    "interactInfo": {"likedCount": "99", "collectedCount": "31", "commentCount": "0"},
    "ipLocation": "__UNDEF__",
}

IMAGE_NOTE = {
    "noteId": NOTE_ID, "type": "normal", "title": "周末探店", "time": "0",
    "desc": "人均50", "user": {"nickname": "小王"},
    "imageList": [{"fileId": "1040g00a", "width": 1080, "height": 1440},
                  {"traceId": "spectrum/1040g00b", "width": "800", "height": "600"},
                  {"fileId": "../../etc/passwd"}],
}


class UrlTests(unittest.TestCase):
    def test_is_note_url(self):
        for good in (NOTE_URL, SHARE_URL, "https://xhslink.cn/a/DemoNote0001",
                     f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_token=t",
                     f"https://www.rednote.com/explore/{NOTE_ID}?xsec_token=t",
                     f"https://www.xiaohongshu.com/user/profile/600000000000000000000099/{NOTE_ID}"):
            self.assertTrue(xhs.is_note_url(good), good)
        for bad in ("https://www.xiaohongshu.com/explore", "https://www.xiaohongshu.com/login",
                    "https://xhslink.com/", "https://evil.com/explore/" + NOTE_ID,
                    "https://xiaohongshu.com.evil.com/explore/" + NOTE_ID, "javascript:alert(1)",
                    f"https://user:pass@www.xiaohongshu.com/explore/{NOTE_ID}",
                    f"https://www.xiaohongshu.com:8443/explore/{NOTE_ID}", None):
            self.assertFalse(xhs.is_note_url(bad), bad)
        self.assertEqual(
            xhs._https_media("http://sns-bak-v1.xhscdn.com:80/stream/v.mp4"),
            "https://sns-bak-v1.xhscdn.com/stream/v.mp4",
        )
        self.assertEqual(xhs._https_media("https://user@sns-bak-v1.xhscdn.com/stream/v.mp4"), "")
        self.assertEqual(xhs._https_media("https://sns-bak-v1.xhscdn.com:8443/stream/v.mp4"), "")

    def test_clean_text(self):
        self.assertEqual(xhs.clean_text("散步#城市漫步[话题]# #周末日常[话题]#  好[笑哭R]看"),
                         "散步#城市漫步 #周末日常 好看")


class ParseTests(unittest.TestCase):
    def test_video_note(self):
        art = xhs.parse_note(_page(VIDEO_NOTE), NOTE_URL)
        self.assertEqual(art.title, "周末公园散步记录 好看")
        self.assertEqual(art.account, "示例博主")
        self.assertEqual(art.published, 1795099128)
        self.assertEqual(art.cover, "https://sns-na-i2.xhscdn.com/1040g008cover?imageView2/2/w/1080/format/jpg")
        self.assertEqual(art.media_kind, "video")
        self.assertFalse(art.has_explicit_title)
        self.assertEqual(art.video_size, (1280, 720))
        self.assertEqual(
            art.video_urls,
            ("https://sns-bak-v1.xhscdn.com/stream/v.mp4",
             "https://sns-video-v2.xhscdn.com/stream/v.mp4?sign=abc&t=1",
             "https://sns-video-v2.xhscdn.com/stream/v265.mp4?sign=x"),
        )
        srcs = re.findall(r'<source src="([^"]+)"', art.content)
        # unsigned backups first, signed master later, h265 after h264, no duplicates or foreign hosts
        self.assertEqual(srcs, ["https://sns-bak-v1.xhscdn.com/stream/v.mp4",
                                "https://sns-video-v2.xhscdn.com/stream/v.mp4?sign=abc&amp;t=1",
                                "https://sns-video-v2.xhscdn.com/stream/v265.mp4?sign=x"])
        self.assertIn('width="1280" height="720"', art.content)
        self.assertIn(f'poster="{art.cover}"', art.content)
        self.assertIn("#城市漫步 #周末日常 好看<br>第二行 &lt;b&gt;", art.content)
        self.assertIn("❤️ 99 · ⭐ 31", art.content)
        self.assertNotIn("💬", art.content)  # zero counts are hidden
        self.assertNotIn("sprite", art.content)
        self.assertNotIn("evil", art.content)

    def test_video_streams_outside_media(self):
        # Some page variants (seen from overseas servers) leave media.stream empty: the streams are then only
        # in mediaV2, a JSON string with snake_case keys, and the original upload in consumer.originVideoKey.
        media_v2 = {"video": {"width": 1920}, "stream": {
            "h265": [{"master_url": "http://sns-video-v2.xhscdn.com/stream/b265.mp4?sign=y"}],
            "h264": [{"width": 1920, "height": 1080, "master_url": "http://sns-video-v2.xhscdn.com/stream/b.mp4?sign=z",
                      "backup_urls": ["http://sns-bak-v6.xhscdn.com/stream/b.mp4", "http://evil.example/b.mp4"]}]}}
        video = {"media": {"stream": {"h264": [], "h265": [], "h266": [], "av1": []}},
                 "mediaV2": json.dumps(media_v2), "consumer": {"originVideoKey": "pre_post/1040g000demo0001"}}
        art = xhs.parse_note(_page({**VIDEO_NOTE, "video": video}), NOTE_URL)
        self.assertEqual(re.findall(r'<source src="([^"]+)"', art.content),
                         ["https://sns-bak-v6.xhscdn.com/stream/b.mp4",
                          "https://sns-video-v2.xhscdn.com/stream/b.mp4?sign=z",
                          "https://sns-video-v2.xhscdn.com/stream/b265.mp4?sign=y",
                          "https://sns-video-bd.xhscdn.com/pre_post/1040g000demo0001"])
        self.assertIn('width="1920" height="1080"', art.content)
        self.assertNotIn("evil", art.content)
        # the original upload alone is enough; a malformed key or mediaV2 is ignored
        for consumer, ok in (({"originVideoKey": "pre_post/abc"}, True), ({"originVideoKey": "../x"}, False),
                             ({"originVideoKey": "a b"}, False), (None, False)):
            note = {**VIDEO_NOTE, "video": {"media": {"stream": {}}, "mediaV2": "{bad", "consumer": consumer}}
            if ok:
                self.assertIn('<source src="https://sns-video-bd.xhscdn.com/pre_post/abc"',
                              xhs.parse_note(_page(note), NOTE_URL).content)
            else:
                with self.assertRaises(A.ArticleError) as cm, self.assertLogs("bridge.xhs", "INFO") as logs:
                    xhs.parse_note(_page(note), NOTE_URL)
                self.assertEqual(cm.exception.code, "xhs_no_video")
                self.assertIn("stream={}", logs.output[0])

    def test_image_note_and_desktop_state(self):
        for page in (_page(IMAGE_NOTE), _page(IMAGE_NOTE, desktop=True)):
            art = xhs.parse_note(page, NOTE_URL)
            self.assertEqual((art.title, art.account, art.published), ("周末探店", "小王", 0))
            imgs = re.findall(r'<img src="([^"]+)"', art.content)
            self.assertEqual(imgs, ["https://sns-na-i2.xhscdn.com/1040g00a?imageView2/2/w/1080/format/jpg",
                                    "https://sns-na-i2.xhscdn.com/spectrum/1040g00b?imageView2/2/w/1080/format/jpg"])
            self.assertIn('width="1080" height="1440"', art.content)
            self.assertIn('referrerpolicy="no-referrer"', art.content)
            self.assertEqual(art.cover, imgs[0])
            self.assertEqual(art.media_kind, "images")
            self.assertTrue(art.has_explicit_title)
            self.assertEqual(art.image_urls, tuple(imgs))

    def test_unusable_pages_fall_back_to_the_original(self):
        for page in ("<html>登录</html>", _page(None), _page({**VIDEO_NOTE, "video": {"media": {}}})):
            with self.assertRaises(A.ArticleError) as cm:
                xhs.parse_note(page, NOTE_URL)
            self.assertTrue(cm.exception.fallback_original)


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_share_link_redirects_and_blocks(self):
        seen = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen.append((str(req.url), req.headers.get("user-agent", "")))
            if req.url.host == "xhslink.com" and req.url.path == "/o/AbC123xyz":
                return httpx.Response(302, headers={
                    "location": f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_token=T&xsec_source=app_share"})
            if req.url.host == "xhslink.com" and req.url.path == "/o/expired":
                return httpx.Response(302, headers={"location": "https://www.xiaohongshu.com/"})
            if req.url.host == "xhslink.com" and req.url.path == "/o/intl":
                return httpx.Response(302, headers={
                    "location": f"https://www.rednote.com/discovery/item/{NOTE_ID}?xsec_token=T"})
            if req.url.host == "xhslink.com" and req.url.path == "/o/away":
                return httpx.Response(302, headers={"location": "https://evil.example/"})
            if req.url.path.startswith("/discovery/item/"):
                return httpx.Response(200, content=_page(VIDEO_NOTE).encode(),
                                      headers={"content-type": "text/html; charset=utf-8"})
            if req.url.path.startswith("/explore/"):
                return httpx.Response(302, headers={"location": "/login?redirectPath=x"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            art = await A.fetch_article(SHARE_URL, client)
            self.assertEqual(art.title, "周末公园散步记录 好看")
            self.assertEqual(art.url,
                             f"https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_token=T&xsec_source=app_share")
            self.assertEqual(seen[0][0], "https://xhslink.com/o/AbC123xyz")
            self.assertIn("iPhone", seen[0][1])  # the mobile page carries the note without a login
            art = await A.fetch_article("https://xhslink.com/o/intl", client)  # overseas: international domain
            self.assertEqual(art.url, f"https://www.rednote.com/discovery/item/{NOTE_ID}?xsec_token=T")
            with self.assertLogs("bridge.xhs", "INFO") as logs, self.assertRaises(A.ArticleError):
                await A.fetch_article("https://xhslink.com/o/away", client)
            self.assertIn("another site: evil.example/", logs.output[0])
            for url, code in (("https://xhslink.com/o/expired", "xhs_blocked"),
                              ("https://xhslink.com/o/away", "xhs_off_host"),
                              (NOTE_URL, "xhs_blocked")):
                with self.assertRaises(A.ArticleError) as cm:
                    await A.fetch_article(url, client)
                self.assertEqual((cm.exception.code, cm.exception.fallback_original), (code, True), url)


class ReaderWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import aiohttp
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="t"), TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
                     BridgeConfig(create_interval_seconds=0, sync_avatar=False, web_app_name="app",
                                  web_app_url="http://127.0.0.1/wxcall", web_app_listen="127.0.0.1:0"),
                     Path(self.tmp.name) / "config.toml")
        self.b = Bridge(cfg, user_client=None, bot_client=None)
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.web = self.b.web_app
        await self.web.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.web.bound_port}/wxcall"

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.tmp.cleanup()

    async def test_link_prefetches_and_reader_plays_video(self):
        calls = []

        async def fake_fetch(url):
            calls.append(url)
            return xhs.parse_note(_page(VIDEO_NOTE), url)

        with mock.patch.object(A, "fetch_article", side_effect=fake_fetch):
            link = self.web.article_link(SHARE_URL)
            m = re.fullmatch(r"https://t\.me/mybot/app\?startapp=r_([A-Za-z0-9]{16})", link or "")
            self.assertIsNotNone(m, link)
            norm = "https://xhslink.com/o/AbC123xyz"
            self.assertEqual(self.b.store.article_url(m.group(1)), norm)
            for _ in range(100):  # prefetched in the background while the share token is fresh
                if self.b.store.get_cached_article(norm):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(calls, [norm])
            self.web.article_cache.delete(norm)  # the page must also work from the SQLite copy
            async with self.http.get(f"{self.base}/read/{m.group(1)}") as r:
                self.assertEqual(r.status, 200)
                page = await r.text()
                csp = r.headers["Content-Security-Policy"]
            self.assertEqual(calls, [norm])
            self.assertIn('<video controls playsinline', page)
            self.assertIn("https://sns-bak-v1.xhscdn.com/stream/v.mp4", page)
            self.assertIn("media-src https:", csp)
            self.assertIn('<meta name="referrer" content="no-referrer">', page)

    async def test_blocked_note_opens_the_original_in_place(self):
        with mock.patch.object(A, "fetch_article",
                               side_effect=A.ArticleError("blocked", code="xhs_blocked", fallback_original=True)):
            link = self.web.article_link(NOTE_URL)
            aid = link.rsplit("r_", 1)[1]
            async with self.http.get(f"{self.base}/read/{aid}") as r:
                self.assertEqual(r.status, 200)
                page = await r.text()
        self.assertIn("location.replace", page)
        self.assertIn(json.dumps(NOTE_URL), page)

    def test_toggle(self):
        self.b.cfg.bridge.xhs_reader = False  # no reader: the card still opens in place
        self.assertEqual(self.web.reader_kind(NOTE_URL), "link")
        self.b.cfg.bridge.links_in_app = False
        self.assertIsNone(self.web.article_link(NOTE_URL))
        self.assertIsNone(self.web.article_link("https://mp.weixin.qq.com/s/abcDEF123"))  # articles are plain links now


class DirectMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_video_and_images_bounds_order_and_ssrf(self):
        from tests.test_bridge import _png

        mp4 = b"\x00\x00\x00\x18ftypmp42XHS_VIDEO_OK"
        big_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"X" * (2 * 1024 * 1024 + 128)
        img1 = _png(64, 64, (220, 40, 60))
        img2 = _png(64, 64, (40, 120, 220))
        flaky_attempts = 0
        seen_urls: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal flaky_attempts
            seen_urls.append(str(req.url))
            assert "referer" not in {k.lower() for k in req.headers}
            path = req.url.path
            if path == "/bad_html.mp4":
                return httpx.Response(200, content=b"<html>forbidden</html>", headers={"content-type": "text/html"})
            if path == "/huge.mp4":
                return httpx.Response(200, content=mp4, headers={"content-length": str(999 * 1024 * 1024)})
            if path == "/ok.mp4":
                return httpx.Response(200, content=mp4, headers={"content-type": "video/mp4"})
            if path == "/spool.mp4":
                return httpx.Response(200, content=big_mp4, headers={"content-type": "video/mp4"})
            if path == "/img1":
                return httpx.Response(200, content=img1, headers={"content-type": "image/png"})
            if path == "/img2":
                flaky_attempts += 1
                if flaky_attempts == 1:
                    return httpx.Response(503)
                return httpx.Response(200, content=img2, headers={"content-type": "image/png"})
            if path == "/bad_img":
                return httpx.Response(200, content=b"not-an-image", headers={"content-type": "text/plain"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # Video skips non-xhscdn, HTML error, oversized stream, and returns the first valid MP4
            vid = await xhs.download_video(
                [
                    "https://evil.example/a.mp4",
                    "https://sns-bak-v1.xhscdn.com/bad_html.mp4",
                    "https://sns-bak-v1.xhscdn.com/huge.mp4",
                    "https://sns-bak-v1.xhscdn.com/ok.mp4",
                ],
                max_bytes=5 * 1024 * 1024,
                client=client,
            )
            self.assertIsNotNone(vid)
            self.assertEqual((vid.filename, vid.mime, vid.read()), ("xhs-video.mp4", "video/mp4", mp4))
            self.assertIsNone(vid.path)
            self.assertFalse(any("evil.example" in u for u in seen_urls))

            # >2 MiB video spools into a private temp directory removed cleanly on Media.close()
            big = await xhs.download_video(
                ["https://sns-bak-v1.xhscdn.com/spool.mp4"],
                max_bytes=5 * 1024 * 1024,
                client=client,
            )
            self.assertIsNotNone(big)
            self.assertIsNotNone(big.path)
            spool_path = Path(big.path)
            self.assertTrue(spool_path.exists())
            self.assertEqual(big.size, len(big_mp4))
            big.close()
            self.assertFalse(spool_path.parent.exists())

            # Images retry transient 503 once, preserve order, ignore invalid bodies, and enforce limit=10
            imgs = await xhs.download_images(
                [
                    "https://sns-na-i2.xhscdn.com/img1",
                    "https://sns-na-i2.xhscdn.com/bad_img",
                    "https://sns-na-i2.xhscdn.com/img2",
                    "https://evil.example/img3",
                ],
                limit=10,
                client=client,
            )
            self.assertEqual([m.read() for m in imgs], [img1, img2])
            self.assertEqual(flaky_attempts, 2)

    async def test_download_images_fast_fails_on_connect_timeouts_and_logs_host_reason(self):
        from tests.fakes import _png

        img1 = _png(64, 64, (10, 20, 30))
        img2 = _png(64, 64, (40, 50, 60))
        img3 = _png(64, 64, (70, 80, 90))

        # 1) 6 images against an unreachable CDN: trips circuit breaker instead of 12 attempts (6 * 2 retries)
        seen_paths: list[str] = []

        async def timeout_handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            await asyncio.sleep(0.01)
            raise httpx.ConnectTimeout("")

        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
            with self.assertLogs("bridge.xhs", level="INFO") as cm:
                imgs = await xhs.download_images(
                    [f"https://sns-na-i2.xhscdn.com/img{i}" for i in range(1, 7)],
                    limit=10,
                    concurrency=4,
                    proxy="http://secret_user:secret_pass@127.0.0.1:7890",
                    client=client,
                )
        self.assertEqual(imgs, [])
        self.assertLessEqual(len(seen_paths), 4)
        self.assertNotIn("/img5", seen_paths)
        self.assertNotIn("/img6", seen_paths)
        joined_logs = "\n".join(cm.output)
        self.assertIn("host=sns-na-i2.xhscdn.com", joined_logs)
        self.assertIn("via proxy", joined_logs)
        self.assertIn("connect timed out", joined_logs)
        self.assertNotIn("secret_user", joined_logs)
        self.assertNotIn("secret_pass", joined_logs)
        self.assertTrue(any("Aborting remaining Xiaohongshu image downloads" in line for line in cm.output))

        # 2) Single transient ConnectTimeout on one image still retries and succeeds when other images succeed
        img2_attempts = 0

        async def one_flaky_timeout(request: httpx.Request) -> httpx.Response:
            nonlocal img2_attempts
            path = request.url.path
            if path == "/img1":
                return httpx.Response(200, content=img1, headers={"content-type": "image/png"})
            if path == "/img2":
                img2_attempts += 1
                if img2_attempts == 1:
                    raise httpx.ConnectTimeout("")
                return httpx.Response(200, content=img2, headers={"content-type": "image/png"})
            if path == "/img3":
                return httpx.Response(200, content=img3, headers={"content-type": "image/png"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(one_flaky_timeout)) as client:
            imgs_ok = await xhs.download_images(
                [
                    "https://sns-na-i2.xhscdn.com/img1",
                    "https://sns-na-i2.xhscdn.com/img2",
                    "https://sns-na-i2.xhscdn.com/img3",
                ],
                limit=10,
                concurrency=4,
                client=client,
            )
        self.assertEqual([m.read() for m in imgs_ok], [img1, img2, img3])
        self.assertEqual(img2_attempts, 2)

        # 3) download_video skips duplicate URLs on a host that already timed out, tries alternate CDN host, logs host+reason
        mp4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 64
        video_reqs: list[str] = []

        async def video_handler(request: httpx.Request) -> httpx.Response:
            video_reqs.append(str(request.url))
            if request.url.host == "sns-bak-v1.xhscdn.com":
                raise httpx.ConnectTimeout("")
            return httpx.Response(200, content=mp4, headers={"content-type": "video/mp4"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(video_handler)) as client:
            with self.assertLogs("bridge.xhs", level="INFO") as vcm:
                vid = await xhs.download_video(
                    [
                        "https://sns-bak-v1.xhscdn.com/a.mp4",
                        "https://sns-bak-v1.xhscdn.com/b.mp4",
                        "https://sns-video-bd.xhscdn.com/ok.mp4",
                    ],
                    max_bytes=5 * 1024 * 1024,
                    client=client,
                )
        self.assertIsNotNone(vid)
        self.assertEqual(vid.read(), mp4)
        self.assertEqual(
            video_reqs,
            [
                "https://sns-bak-v1.xhscdn.com/a.mp4",
                "https://sns-video-bd.xhscdn.com/ok.mp4",
            ],
        )
        vlogs = "\n".join(vcm.output)
        self.assertIn("host=sns-bak-v1.xhscdn.com", vlogs)
        self.assertIn("connect timed out", vlogs)

    def test_format_xhs_caption_clean_no_stats_and_remaining_hint(self):
        from bridge.formatting import format_xhs_caption

        # Untitled long video note: no duplicate title, expandable blockquote, safe #tags, no stats
        cap_vid = format_xhs_caption(
            account="示例博主",
            title="周末公园散步记录 好看",
            has_explicit_title=False,
            description=(
                "周末公园散步记录，今天天气超级好，沿湖走了将近五公里还顺路喝了一杯手冲咖啡，"
                "一路上微风习习阳光洒在水面上特别治愈，感觉整个人都彻底放松了下来 #城市漫步 #周末日常"
            ),
            orig_url=NOTE_URL,
            is_album=False,
        )
        self.assertTrue(cap_vid.startswith("📕 <b>小红书 · 示例博主</b>\n<blockquote expandable>"))
        self.assertNotIn("<b>周末公园散步记录 好看</b>", cap_vid)
        self.assertIn("\n<i>#\u2060城市漫步 #\u2060周末日常</i></blockquote>", cap_vid)
        self.assertNotIn("❤️", cap_vid)
        self.assertNotIn("原链接", cap_vid)  # single video/photo puts link in inline button

        # Album with 15 images (sent 10): clean title + body + remaining hint linking to original
        cap_15 = format_xhs_caption(
            account="小王",
            title="周末探店",
            has_explicit_title=True,
            description="人均50",
            orig_url=NOTE_URL,
            is_album=True,
            sent_images=10,
            total_images=15,
        )
        self.assertEqual(
            cap_15,
            "📕 <b>小红书 · 小王</b>\n"
            "<blockquote><b>周末探店</b>\n人均50</blockquote>\n"
            f'<i>共 15 张，剩余 5 张请点 <a href="{NOTE_URL.replace("&", "&amp;")}">原链接</a> 查看</i>',
        )

class DirectBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests.fakes import BridgeTestMixin

        await BridgeTestMixin.asyncSetUp(self)

    async def asyncTearDown(self):
        from tests.fakes import BridgeTestMixin

        await BridgeTestMixin.asyncTearDown(self)

    async def test_bridge_direct_xhs_video_single_photo_15_photo_album_and_fallback(self):
        from tests.fakes import _png
        from bridge.wechat import Media

        daemon, b, bot = self.daemon, self.b, self.b.bot
        self.assertIsNone(b.web_app)  # works even WITHOUT Mini App configured
        daemon.add_thread("wxid_alice", "Alice")
        b.store.link("wxid_alice", -1001, "Alice")

        mp4 = b"\x00\x00\x00\x18ftypmp42XHS_VID"
        cov_png = _png(320, 180, (255, 36, 66))
        pic_pngs = [_png(120, 120, (i * 15 % 255, 80, 160)) for i in range(15)]

        # 1) Video note -> native video with official cover, clean caption, and inline 原链接 button
        vid_art = xhs.parse_note(_page(VIDEO_NOTE), NOTE_URL)
        daemon.add_message(
            "m_xhs_vid", "wxid_alice", "[Link] 视频", type_=49, appMessageType=5,
            link={"title": "视频", "description": "摘要", "url": NOTE_URL},
        )
        with (
            mock.patch.object(A, "fetch_article", new=mock.AsyncMock(return_value=vid_art)),
            mock.patch.object(xhs, "download_video", new=mock.AsyncMock(return_value=Media(mp4, "video/mp4", "xhs-video.mp4"))),
            mock.patch.object(xhs, "download_image", new=mock.AsyncMock(return_value=Media(cov_png, "image/png", "cov.png"))),
            mock.patch("bridge.stickers.extract_video_meta_and_thumb", return_value=(1280, 720, 12.0, b"\xff\xd8\xffraw")),
        ):
            await b.forward_to_tg(-1001, daemon.threads["wxid_alice"], daemon.messages["m_xhs_vid"])

        sent_vid = bot.sent[-1]
        self.assertEqual((sent_vid.file.name, sent_vid.file.read()), ("xhs-video.mp4", mp4))
        self.assertTrue(sent_vid.kwargs["supports_streaming"])
        self.assertEqual(sent_vid.kwargs["thumb"].name, "thumb.jpg")
        self.assertEqual(sent_vid.kwargs["cover"].name, "cover.jpg")
        self.assertIn("📕 <b>小红书 · 示例博主</b>", sent_vid.kwargs["caption"])
        self.assertNotIn("❤️", sent_vid.kwargs["caption"])
        self.assertEqual(sent_vid.kwargs["buttons"][0][0].text, "🔗 原链接")

        # 2) Single-photo copy-link text share -> extracts single photo + clean caption + inline button
        one_note = {
            **IMAGE_NOTE,
            "imageList": [{"fileId": "1040g00one", "width": 1080, "height": 1440}],
        }
        one_art = xhs.parse_note(_page(one_note), SHARE_URL)
        daemon.add_message(
            "m_xhs_one", "wxid_alice",
            f"87 小王发布了一篇小红书笔记，快来看吧！ 😆 abcd1234 😆 {SHARE_URL}，复制本条信息，打开小红书查看！",
            type_=1,
        )
        with (
            mock.patch.object(A, "fetch_article", new=mock.AsyncMock(return_value=one_art)),
            mock.patch.object(xhs, "download_images", new=mock.AsyncMock(return_value=[Media(pic_pngs[0], "image/png", "xhs-1.png")])),
        ):
            await b.forward_to_tg(-1001, daemon.threads["wxid_alice"], daemon.messages["m_xhs_one"])

        sent_one = bot.sent[-1]
        self.assertEqual(sent_one.file.name, "xhs-1.png")
        self.assertEqual(
            sent_one.kwargs["caption"],
            "📕 <b>小红书 · 小王</b>\n<blockquote><b>周末探店</b>\n人均50</blockquote>",
        )
        self.assertEqual(sent_one.kwargs["buttons"][0][0].text, "🔗 原链接")

        # 3) 15-photo note -> downloads ONLY first 10 images, sends 10-photo album + remaining 5 hint
        many_note = {
            **IMAGE_NOTE,
            "imageList": [{"fileId": f"1040g00img{i:02d}", "width": 1080, "height": 1440} for i in range(15)],
        }
        many_art = xhs.parse_note(_page(many_note), NOTE_URL)
        seen_limit = {}

        async def fake_dl_imgs(urls, *, limit=10, **_kw):
            seen_limit["total_urls"] = len(urls)
            seen_limit["limit"] = limit
            return [Media(pic_pngs[i], "image/png", f"xhs-{i + 1}.png") for i in range(min(limit, len(urls)))]

        daemon.add_message(
            "m_xhs_15", "wxid_alice", "[Link] 15图", type_=49, appMessageType=5,
            link={"title": "周末探店", "description": "人均50", "url": NOTE_URL},
        )
        with (
            mock.patch.object(A, "fetch_article", new=mock.AsyncMock(return_value=many_art)),
            mock.patch.object(xhs, "download_images", side_effect=fake_dl_imgs),
        ):
            await b.forward_to_tg(-1001, daemon.threads["wxid_alice"], daemon.messages["m_xhs_15"])

        self.assertEqual(seen_limit, {"total_urls": 15, "limit": 10})
        sent_album = bot.sent[-1]
        self.assertIsInstance(sent_album.file, list)
        self.assertEqual(len(sent_album.file), 10)
        self.assertIn("共 15 张，剩余 5 张请点", sent_album.kwargs["caption"])
        self.assertNotIn("❤️", sent_album.kwargs["caption"])
        self.assertNotIn("buttons", sent_album.kwargs)

        # 4) Blocked note falls back seamlessly to standard Xiaohongshu link card
        fake_card = _png(800, 220, (255, 255, 255))
        daemon.add_message(
            "m_xhs_blk", "wxid_alice", "[Link] 拦截", type_=49, appMessageType=5,
            link={"title": "被拦截笔记", "description": "摘要", "url": NOTE_URL},
        )
        with (
            mock.patch.object(A, "fetch_article", side_effect=A.ArticleError("blocked", code="xhs_blocked", fallback_original=True)),
            mock.patch("bridge.cards.render_link_card", return_value=fake_card),
        ):
            await b.forward_to_tg(-1001, daemon.threads["wxid_alice"], daemon.messages["m_xhs_blk"])
        sent_blk = bot.sent[-1]
        self.assertEqual(sent_blk.file.name, "link-card.png")
        self.assertEqual(sent_blk.kwargs["buttons"][0][0].text, "📕 打开小红书")

        # 5) Disabling xhs_direct_media skips fetching and sends link card directly
        b.cfg.bridge.xhs_direct_media = False
        daemon.add_message(
            "m_xhs_off", "wxid_alice", "[Link] 关闭直发", type_=49, appMessageType=5,
            link={"title": "卡片模式", "description": "摘要", "url": NOTE_URL},
        )
        with (
            mock.patch.object(A, "fetch_article", side_effect=AssertionError("must not fetch when disabled")),
            mock.patch("bridge.cards.render_link_card", return_value=fake_card),
        ):
            await b.forward_to_tg(-1001, daemon.threads["wxid_alice"], daemon.messages["m_xhs_off"])
        self.assertEqual(bot.sent[-1].file.name, "link-card.png")

    async def test_download_video_cancellation_cleans_up_temp_dir(self):
        created_dirs: list[Path] = []
        orig_mkdtemp = xhs.tempfile.mkdtemp
        spool_ready = asyncio.Event()

        def track_mkdtemp(*args, **kwargs):
            d = orig_mkdtemp(*args, **kwargs)
            created_dirs.append(Path(d))
            return d

        class _CancellingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"A" * 2048
                spool_ready.set()
                await asyncio.sleep(10)

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "video/mp4"}, stream=_CancellingStream())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                mock.patch.object(xhs, "_SPOOL_MEDIA_BYTES", 512),
                mock.patch.object(xhs.tempfile, "mkdtemp", side_effect=track_mkdtemp),
            ):
                task = asyncio.create_task(
                    xhs.download_video(["https://sns-bak-v1.xhscdn.com/stream/v.mp4"], 10 * 1024 * 1024, client=client)
                )
                await asyncio.wait_for(spool_ready.wait(), timeout=5.0)
                # Give one tick so the spool file is created on disk before cancelling
                for _ in range(50):
                    if created_dirs:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(len(created_dirs), 1)
                self.assertTrue(created_dirs[0].exists())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertFalse(created_dirs[0].exists())


if __name__ == "__main__":
    unittest.main()
