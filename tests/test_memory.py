"""Tests for runtime memory optimizations: lazy imports, idle cleanup, disk spill, and bounded caches."""
from __future__ import annotations

import ast
import asyncio
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from PIL import Image

from bridge import article as A
from bridge import cards, core, mem, stickers
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.store import Store
from bridge.wechat import Media


class LazyImportTests(unittest.TestCase):
    def test_importing_core_skips_webapp_aiohttp_web_article_curl_cffi_pil_draw_font_segno_and_rlottie(self):
        code = (
            "import sys, bridge.core, bridge.cards, bridge.stickers; "
            "bridge.cards.extract_text_link('hello https://example.com'); "
            "bad = [m for m in ("
            "'bridge.webapp', 'aiohttp.web', 'bridge.article', 'curl_cffi', 'rlottie_python', "
            "'PIL.ImageFont', 'PIL.ImageDraw', 'PIL.ImageChops', 'segno'"
            ") if m in sys.modules]; "
            "assert not bad, f'eagerly imported: {bad}'"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_importing_cards_and_stickers_skips_pillow_until_render(self):
        code = (
            "import sys, bridge.cards, bridge.stickers; "
            "bridge.cards.extract_text_link('hi https://mp.weixin.qq.com/s/abc'); "
            "assert 'PIL' not in sys.modules, 'PIL should stay unloaded for text link extraction'"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_importing_article_skips_curl_cffi(self):
        code = (
            "import sys, bridge.article; "
            "assert 'curl_cffi' not in sys.modules, 'curl_cffi should be lazy-loaded'"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_pil_plugin_filter_supports_webp_without_loading_avif_or_niche_plugins(self):
        code = (
            "import io, sys, bridge.stickers as st\n"
            "st._ensure_pil()\n"
            "buf = io.BytesIO()\n"
            "st.Image.new('RGBA', (8, 8), (10, 20, 30, 255)).save(buf, 'WEBP')\n"
            "buf.seek(0)\n"
            "with st.Image.open(buf) as im:\n"
            "    assert im.format == 'WEBP' and im.size == (8, 8)\n"
            "bad = [m for m in ('PIL._avif', 'PIL.AvifImagePlugin', 'PIL.PsdImagePlugin', 'PIL.PdfImagePlugin', 'PIL.EpsImagePlugin') if m in sys.modules]\n"
            "assert not bad, f'unexpected niche PIL plugins loaded: {bad}'\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


class ClientAndStoreMemoryTests(unittest.TestCase):
    def test_topics_mode_skips_user_client_and_caps_entity_cache(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg_topics = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b_topics = core.Bridge(cfg_topics)
            try:
                self.assertIsNone(b_topics.user)
                self.assertFalse((Path(tmp) / "data" / "user.session").exists())
                self.assertEqual(b_topics.bot._entity_cache_limit, core.TG_ENTITY_CACHE_LIMIT)
                self.assertEqual(b_topics.bot.session._conn.execute("PRAGMA cache_size").fetchone()[0], -512)
                self.assertEqual(b_topics.bot.session._conn.execute("PRAGMA temp_store").fetchone()[0], 1)
                self.assertIsNone(b_topics.web_app)
            finally:
                asyncio.run(b_topics.close())

            cfg_groups = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="groups"),
                Path(tmp) / "config.toml",
            )
            b_groups = core.Bridge(cfg_groups)
            try:
                self.assertIsNotNone(b_groups.user)
                self.assertEqual(b_groups.user._entity_cache_limit, core.TG_ENTITY_CACHE_LIMIT)
                self.assertEqual(b_groups.bot._entity_cache_limit, core.TG_ENTITY_CACHE_LIMIT)
                self.assertEqual(b_groups.user.session._conn.execute("PRAGMA cache_size").fetchone()[0], -512)
            finally:
                asyncio.run(b_groups.close())

    def test_wechat_client_skips_tls_verify_only_for_plain_http(self):
        from bridge import wechat

        seen_verify: list[object] = []

        class FakeAsyncClient:
            def __init__(self, **kw):
                seen_verify.append(kw.get("verify", "DEFAULT"))

            async def aclose(self):
                pass

        with mock.patch.object(wechat.httpx, "AsyncClient", FakeAsyncClient):
            c_http = wechat.WeChatClient("http://127.0.0.1:6174", "tok")
            c_https = wechat.WeChatClient("https://wechat.example.com", "tok")
            asyncio.run(c_http.close())
            asyncio.run(c_https.close())
        self.assertEqual(seen_verify, [False, True])

    def test_trim_idle_memory_sweeps_ttl_caches_and_shrinks_tg_sessions(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="groups"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                now = 10_000.0
                b._contact_name_cache["wxid_old"] = ("R", "N", now - core.CONTACT_NAME_TTL - 10.0)
                b._contact_name_cache["wxid_fresh"] = ("R2", "N2", now - 5.0)
                b._sent_card_echoes[("t1", "c1")] = ({"id": "1"}, now - 120.0)
                b._self_sent_user_msgs[(1, 2)] = now - 1.0
                shrink_calls: list[object] = []
                with mock.patch.object(core, "_shrink_tg_session", side_effect=shrink_calls.append), \
                     mock.patch.object(core, "schedule_trim_memory") as sched, \
                     mock.patch.object(core.time, "monotonic", return_value=now):
                    b._trim_idle_memory(min_interval=0.0)
                self.assertNotIn("wxid_old", b._contact_name_cache)
                self.assertIn("wxid_fresh", b._contact_name_cache)
                self.assertEqual(b._sent_card_echoes, {})
                self.assertEqual(b._self_sent_user_msgs, {})
                self.assertEqual(shrink_calls, [b.user, b.bot])
                sched.assert_called_once_with(min_interval=0.0)
            finally:
                asyncio.run(b.close())

    def test_store_sets_bounded_sqlite_cache_and_journal_limit(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = Store(Path(tmp) / "s.db")
            try:
                cache_size = store.db.execute("PRAGMA cache_size").fetchone()[0]
                synchronous = store.db.execute("PRAGMA synchronous").fetchone()[0]
                busy_timeout = store.db.execute("PRAGMA busy_timeout").fetchone()[0]
                journal_limit = store.db.execute("PRAGMA journal_size_limit").fetchone()[0]
                temp_store = store.db.execute("PRAGMA temp_store").fetchone()[0]
                self.assertEqual(cache_size, -2048)
                self.assertEqual(synchronous, 1)  # NORMAL
                self.assertEqual(busy_timeout, 5000)
                self.assertEqual(journal_limit, 4194304)
                self.assertEqual(temp_store, 1)
                indexes = {
                    r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                self.assertIn("tg_fwd_index_server", indexes)
                self.assertIn("msgmap_side_tg_msg", indexes)
                # shrink_memory() is safe when idle, inside a transaction, and after close().
                store.shrink_memory()
                with store._tx():
                    store.shrink_memory()
                store.close()
                store.shrink_memory()
            finally:
                store.close()

    def test_docker_and_compose_configure_glibc_malloc_and_precompiled_bytecode(self):
        from bridge import wechat

        root = Path(__file__).resolve().parent.parent
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        compose = (root / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("PYTHONMALLOC=malloc", dockerfile)
        self.assertIn("PYTHONNODEBUGRANGES=1", dockerfile)
        self.assertIn("MALLOC_ARENA_MAX=2", dockerfile)
        self.assertIn("MALLOC_TRIM_THRESHOLD_=65536", dockerfile)
        self.assertIn("bridge._slim_telethon", dockerfile)
        self.assertIn("AS stdlib-compiled", dockerfile)
        self.assertIn("COPY --from=stdlib-compiled /stage/usr/lib/python3.13 /usr/lib/python3.13", dockerfile)
        self.assertIn("compileall -b -q -f /opt/dist-packages/telethon/tl", dockerfile)
        self.assertIn("compileall -q", dockerfile)
        self.assertIn('"/usr/bin/python", "-OO", "-m", "bridge"', dockerfile)
        self.assertIn("PYTHONMALLOC", compose)
        self.assertIn("MALLOC_ARENA_MAX", compose)
        self.assertIn("MALLOC_TRIM_THRESHOLD_", compose)
        self.assertEqual(wechat.MEDIA_SPILL_BYTES, 1 * 1024 * 1024)


class IdleCleanupAndBoundsTests(unittest.IsolatedAsyncioTestCase):
    async def test_article_fetcher_closes_idle_session_and_recreates_on_next_fetch(self):
        created: list[object] = []

        class FakeCurlSession:
            def __init__(self, **kw):
                self.closed = False
                created.append(self)

            async def close(self):
                self.closed = True

        async def fake_fetch(url, session, *, uses_curl):
            return A.Article(url=url, title="ok")

        with mock.patch.object(A, "_CurlAsyncSession", FakeCurlSession), \
             mock.patch.object(A, "_fetch_with_session", side_effect=fake_fetch):
            fetcher = A.ArticleFetcher(idle_timeout=0.05)
            await fetcher.fetch("https://www.xiaohongshu.com/explore/0123456789abcdef01234567")
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].closed)
            await asyncio.sleep(0.12)
            self.assertTrue(created[0].closed)
            self.assertIsNone(fetcher._session)
            # Subsequent fetch transparently opens a fresh session.
            await fetcher.fetch("https://www.xiaohongshu.com/explore/0123456789abcdef01234567")
            self.assertEqual(len(created), 2)
            self.assertFalse(created[1].closed)
            await fetcher.close()
            self.assertTrue(created[1].closed)

    def test_article_fetcher_isolates_curl_cffi_in_idle_exiting_worker_subprocess(self):
        env = os.environ.copy()
        env["PYTHONWARNINGS"] = "error::ResourceWarning"
        script = (
            "import asyncio, json, sys\n"
            "from bridge import article as A\n"
            "async def run():\n"
            "    fetcher = A.ArticleFetcher(idle_timeout=0.15)\n"
            "    err_code = ''\n"
            "    try:\n"
            "        await fetcher.fetch('https://example.com/not-supported')\n"
            "    except A.ArticleError as e:\n"
            "        err_code = e.code\n"
            "    pid1 = fetcher._worker_proc.pid if fetcher._worker_proc is not None else None\n"
            "    await asyncio.sleep(0.35)\n"
            "    closed_on_idle = fetcher._worker_proc is None\n"
            "    # Second fetch transparently spawns a fresh worker.\n"
            "    try:\n"
            "        await fetcher.fetch('https://example.com/not-supported-2')\n"
            "    except A.ArticleError:\n"
            "        pass\n"
            "    pid2 = fetcher._worker_proc.pid if fetcher._worker_proc is not None else None\n"
            "    await fetcher.close()\n"
            "    closed_after_close = fetcher._worker_proc is None\n"
            "    print(json.dumps({\n"
            "        'err_code': err_code,\n"
            "        'pid1': pid1,\n"
            "        'pid2': pid2,\n"
            "        'closed_on_idle': closed_on_idle,\n"
            "        'closed_after_close': closed_after_close,\n"
            "        'curl_in_parent': 'curl_cffi' in sys.modules,\n"
            "        'cffi_in_parent': '_cffi_backend' in sys.modules,\n"
            "    }))\n"
            "asyncio.run(run())\n"
        )
        res = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        out = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(out["err_code"], "invalid_url")
        self.assertIsNotNone(out["pid1"])
        self.assertIsNotNone(out["pid2"])
        self.assertNotEqual(out["pid1"], out["pid2"])
        self.assertTrue(out["closed_on_idle"])
        self.assertTrue(out["closed_after_close"])
        self.assertFalse(out["curl_in_parent"])
        self.assertFalse(out["cffi_in_parent"])

    async def test_cards_clear_caches_and_idle_timer(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                cards._load_font(None, 24)
                self.assertGreater(cards._load_font.cache_info().currsize, 0)
                b._card_cache_idle_seconds = 0.04
                b._schedule_card_cache_clear()
                await asyncio.sleep(0.1)
                self.assertEqual(cards._load_font.cache_info().currsize, 0)
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()

    async def test_sender_names_cache_is_bounded(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                async def fake_contact_names(wx_id, *, fresh=False):
                    return f"R_{wx_id}", f"N_{wx_id}"

                b._contact_names = fake_contact_names
                with mock.patch.object(core, "NAMES_CACHE_MAX", 5):
                    for i in range(8):
                        await b._sender_name({"threadId": "t1", "senderId": f"u{i}"})
                    self.assertEqual(len(b.names), 5)
                    self.assertNotIn(("t1", "u0"), b.names)
                    self.assertIn(("t1", "u7"), b.names)
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()


class TelegramMediaSpillTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_telegram_video_spills_to_disk_streams_upload_and_cleans_up(self):
        payload = b"\x00\x00\x00\x18ftypmp42" + (b"V" * 200)
        uploaded: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/uploads"):
                uploaded.append(request.read())
                return httpx.Response(200, json={"id": "src-disk-1"})
            if request.url.path.endswith("/sends"):
                return httpx.Response(200, json={"id": "job1", "state": "completed"})
            return httpx.Response(404, json={"error": {"code": "not_found"}})

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                await b.wx.http.aclose()
                b.wx.http = httpx.AsyncClient(
                    transport=httpx.MockTransport(handler),
                    headers={"Authorization": "Bearer tok"},
                )
                b.wx.account = "acc1"

                seen_targets: list[object] = []

                async def fake_download(file=None):
                    seen_targets.append(file)
                    self.assertIsInstance(file, str)
                    with open(file, "wb") as fp:
                        fp.write(payload)
                    return file

                msg = SimpleNamespace(
                    file=SimpleNamespace(size=len(payload), mime_type="video/mp4", ext=".mp4", name="big.mp4"),
                    photo=None, sticker=None, voice=None, gif=None, video=True, video_note=None,
                    download_media=fake_download,
                )

                with mock.patch("bridge.wechat.MEDIA_SPILL_BYTES", 64):
                    kind, media = await b._tg_media(msg)
                self.assertEqual(kind, "video")
                self.assertIsInstance(media, Media)
                self.assertEqual(media.data, b"")
                self.assertIsNotNone(media.path)
                temp_dir = os.path.dirname(media.path)
                self.assertTrue(os.path.isfile(media.path))

                try:
                    res = await b.wx.send_media("wxid_bob", kind, media, "k-spill")
                    self.assertEqual(res["state"], "completed")
                finally:
                    media.close()

                self.assertEqual(len(uploaded), 1)
                self.assertIn(payload, uploaded[0])
                self.assertFalse(os.path.exists(temp_dir))
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()

    async def test_large_telegram_image_document_spills_and_validates_without_copy(self):
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (30, 90, 180)).save(buf, "JPEG", quality=95)
        jpg_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                async def fake_download(file=None):
                    self.assertIsInstance(file, str)
                    with open(file, "wb") as fp:
                        fp.write(jpg_bytes)
                    return file

                msg = SimpleNamespace(
                    file=SimpleNamespace(size=len(jpg_bytes), mime_type="image/jpeg", ext=".jpg", name="orig.jpg"),
                    photo=None, sticker=None, voice=None, gif=None, video=None, video_note=None,
                    download_media=fake_download,
                )

                with mock.patch("bridge.wechat.MEDIA_SPILL_BYTES", 64):
                    kind, media = await b._tg_media(msg)
                self.assertEqual(kind, "image")
                self.assertIsInstance(media, Media)
                self.assertEqual(media.data, b"")
                self.assertIsNotNone(media.path)
                temp_dir = os.path.dirname(media.path)
                self.assertEqual(media.read(), jpg_bytes)
                media.close()
                self.assertFalse(os.path.exists(temp_dir))
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()

    async def test_large_telegram_gif_spills_to_disk_and_supports_path_or_fallback(self):
        gif_payload = b"GIF89a" + (b"G" * 200)
        sticker_out = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics", gif_as_sticker=True),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                created_dirs: list[str] = []

                async def fake_download(file=None):
                    self.assertIsInstance(file, str)
                    created_dirs.append(os.path.dirname(file))
                    with open(file, "wb") as fp:
                        fp.write(gif_payload)
                    return file

                msg = SimpleNamespace(
                    file=SimpleNamespace(size=len(gif_payload), mime_type="image/gif", ext=".gif", name="big.gif"),
                    photo=None, sticker=None, voice=None, gif=True, video=None, video_note=None,
                    download_media=fake_download,
                )

                # 1) When gif_to_wechat_sticker accepts `path=`, pass b"" + path= without loading into RAM
                seen_calls: list[tuple] = []

                async def fake_gif_with_path(data, mime, *, cache=None, path=None):
                    seen_calls.append((data, mime, path))
                    self.assertEqual(data, b"")
                    self.assertIsNotNone(path)
                    self.assertTrue(os.path.isfile(path))
                    return ("gif", sticker_out)

                with mock.patch("bridge.wechat.MEDIA_SPILL_BYTES", 64), \
                     mock.patch.object(stickers, "gif_to_wechat_sticker", fake_gif_with_path):
                    kind, media = await b._tg_media(msg)
                self.assertEqual(kind, "sticker")
                self.assertEqual(media.data, sticker_out)
                self.assertEqual(len(seen_calls), 1)
                # Temp dir cleaned up after successful conversion
                self.assertFalse(os.path.exists(created_dirs[-1]))

                # 2) When gif_to_wechat_sticker fails on image/gif, fallback Media keeps disk path (zero copy)
                async def fake_gif_fail(data, mime, *, cache=None):
                    self.assertEqual(data, gif_payload)
                    return "too_large"

                with mock.patch("bridge.wechat.MEDIA_SPILL_BYTES", 64), \
                     mock.patch.object(stickers, "gif_to_wechat_sticker", fake_gif_fail):
                    kind2, media2 = await b._tg_media(msg)
                self.assertEqual(kind2, "file")
                self.assertEqual(media2.data, b"")
                self.assertIsNotNone(media2.path)
                self.assertTrue(os.path.isfile(media2.path))
                tmp_dir2 = os.path.dirname(media2.path)
                media2.close()
                self.assertFalse(os.path.exists(tmp_dir2))
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()

    async def test_names_and_contact_cache_true_lru_and_singleflight(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="topics"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                contact_calls = 0
                gate = asyncio.Event()

                async def slow_contact(wx_id: str) -> dict:
                    nonlocal contact_calls
                    contact_calls += 1
                    await gate.wait()
                    return {"remark": f"R_{wx_id}", "nickname": f"N_{wx_id}"}

                b.wx.contact = slow_contact

                # Concurrent lookups for the same wx_id deduplicate to a single wx.contact call
                t1 = asyncio.create_task(b._contact_names("wxid_same"))
                t2 = asyncio.create_task(b._contact_names("wxid_same"))
                await asyncio.sleep(0.01)
                gate.set()
                r1, r2 = await asyncio.gather(t1, t2)
                self.assertEqual(r1, ("R_wxid_same", "N_wxid_same"))
                self.assertEqual(r2, ("R_wxid_same", "N_wxid_same"))
                self.assertEqual(contact_calls, 1)

                # True LRU on self.names: touching u0 keeps it alive when u3 causes eviction
                async def fake_contact_names(wx_id, *, fresh=False):
                    return f"R_{wx_id}", f"N_{wx_id}"

                b._contact_names = fake_contact_names
                with mock.patch.object(core, "NAMES_CACHE_MAX", 3):
                    await b._sender_name({"threadId": "t1", "senderId": "u0"})
                    await b._sender_name({"threadId": "t1", "senderId": "u1"})
                    await b._sender_name({"threadId": "t1", "senderId": "u2"})
                    # Touch u0 -> u1 becomes LRU
                    await b._sender_name({"threadId": "t1", "senderId": "u0"})
                    await b._sender_name({"threadId": "t1", "senderId": "u3"})
                    self.assertIn(("t1", "u0"), b.names)
                    self.assertNotIn(("t1", "u1"), b.names)
                    self.assertIn(("t1", "u2"), b.names)
                    self.assertIn(("t1", "u3"), b.names)
            finally:
                await b.close()
                b.store.db.close()
                b.bot.session.close()


class StickerAndMemTests(unittest.TestCase):
    def test_streaming_pam_reader_handles_rgba_and_rgb_frames(self):
        p1 = bytes([255, 0, 0, 128] * 4)
        p2 = bytes([0, 255, 0] * 4)
        raw_pam = (
            b"P7\nWIDTH 2\nHEIGHT 2\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n" + p1
            + b"P7\nWIDTH 2\nHEIGHT 2\nDEPTH 3\nMAXVAL 255\nTUPLTYPE RGB\nENDHDR\n" + p2
        )
        frames, w, h = stickers._read_pam_rgba_frames(io.BytesIO(raw_pam))
        self.assertEqual((len(frames), w, h), (2, 2, 2))
        self.assertEqual(frames[0].mode, "RGBA")
        self.assertEqual(frames[1].mode, "RGBA")
        self.assertEqual(frames[0].getpixel((0, 0)), (255, 0, 0, 128))
        self.assertEqual(frames[1].getpixel((0, 0)), (0, 255, 0, 255))

        # clean_alpha=True zeroes faint sub-128 alpha pixels on arrival without extra cache copies.
        p_faint = bytes([200, 100, 50, 40] * 4)
        pam_faint = b"P7\nWIDTH 2\nHEIGHT 2\nDEPTH 4\nMAXVAL 255\nTUPLTYPE RGB_ALPHA\nENDHDR\n" + p_faint
        cleaned, _, _ = stickers._read_pam_rgba_frames(io.BytesIO(pam_faint), clean_alpha=True)
        self.assertEqual(cleaned[0].getpixel((0, 0)), (0, 0, 0, 0))

    def test_precleaned_frames_skip_duplicate_pil_cache_on_target_size(self):
        frames = [
            Image.new("RGBA", (32, 32), (255, 0, 0, 255)),
            Image.new("RGBA", (32, 32), (0, 255, 0, 255)),
        ]
        with mock.patch.object(stickers, "_clean_rgba_alpha", wraps=stickers._clean_rgba_alpha) as clean_spy:
            out = stickers._encode_rgba_attempts_to_gif(
                ((32, 10.0, 256, "diff", "none"),),
                0.2,
                10.0,
                lambda edge: (edge, edge),
                lambda n: [i % len(frames) for i in range(n)],
                lambda idx, _w, _h: frames[idx],
                None,
                None,
                precleaned_size=(32, 32),
            )
        self.assertTrue(out.startswith((b"GIF87a", b"GIF89a")))
        self.assertEqual(clean_spy.call_count, 0)

    def test_pairing_queues_remove_empty_chat_entries_and_closed_dial_drops_members(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cfg = Config(
                WeChatConfig(token="tok"),
                TelegramConfig(api_id=1, api_hash="h", bot_token="1:a"),
                BridgeConfig(mode="groups"),
                Path(tmp) / "config.toml",
            )
            b = core.Bridge(cfg)
            try:
                fp = ("text", "hello")
                b._pair(-500, fp, bot=("wx_t1", "m1", "s1"))
                self.assertIn(-500, b.unpaired_bot)
                b._pair(-500, fp, user=42)
                self.assertNotIn(-500, b.unpaired_bot)
                self.assertNotIn(-500, b.unpaired_user)

                b._pair_tg_user_msg(-500, fp, user_id=10)
                self.assertIn(-500, b._unpaired_tg_user)
                b._pair_tg_user_msg(-500, fp, bot_id=11)
                self.assertNotIn(-500, b._unpaired_tg_user)
                self.assertNotIn(-500, b._unpaired_tg_bot)

                # Periodic sweep removes stale entries across inactive chats in all 4 pairing dicts.
                b.unpaired_bot[-601].append((("text", "old1"), ("wx1", "m1", "s1"), 10.0))
                b.unpaired_user[-602].append((("text", "old2"), 99, 10.0))
                b._unpaired_tg_user[-603].append((("text", "old3"), 100, 10.0))
                b._unpaired_tg_bot[-604].append((("text", "old4"), 101, 10.0))
                b.unpaired_bot[-605].append((("text", "fresh"), ("wx2", "m2", "s2"), 900.0))
                removed = b._sweep_unpaired(now=1000.0, max_age=300.0)
                self.assertEqual(removed, 4)
                self.assertNotIn(-601, b.unpaired_bot)
                self.assertNotIn(-602, b.unpaired_user)
                self.assertNotIn(-603, b._unpaired_tg_user)
                self.assertNotIn(-604, b._unpaired_tg_bot)
                self.assertIn(-605, b.unpaired_bot)

                req = {
                    "dial_id": "d1",
                    "kind": "conference",
                    "call_type": "voice",
                    "thread_id": "room@chatroom",
                    "name": "Test Group",
                    "chat_id": -1001,
                    "msg_id": 99,
                    "live": True,
                    "dialing": False,
                    "call_id": None,
                    "expire_task": None,
                    "members": [{"id": f"u{i}", "label": f"User {i}", "search": f"u{i}"} for i in range(50)],
                    "names": {f"u{i}": f"User {i}" for i in range(50)},
                    "selected": ["u1", "u2"],
                    "page": 0,
                    "status_text": "ready",
                }
                b.bot.edit_message = mock.AsyncMock()
                asyncio.run(b._close_dial_request(req, "expired"))
                self.assertNotIn("members", req)
                self.assertEqual(set(req["names"]), {"u1", "u2"})
            finally:
                asyncio.run(b.close())

    def test_rgba_frames_have_alpha_supports_pil_and_bytes(self):
        opaque = Image.new("RGBA", (4, 4), (10, 20, 30, 255))
        transparent = Image.new("RGBA", (4, 4), (10, 20, 30, 0))
        self.assertFalse(stickers._rgba_frames_have_alpha([opaque]))
        self.assertTrue(stickers._rgba_frames_have_alpha([opaque, transparent]))
        self.assertFalse(stickers._rgba_frames_have_alpha([opaque.tobytes()]))
        self.assertTrue(stickers._rgba_frames_have_alpha([transparent.tobytes()]))

    def test_tgs_disables_rlottie_model_cache_and_destroys_animation(self):
        lottie = {"v": "5.5.2", "fr": 30, "ip": 0, "op": 1, "w": 64, "h": 64, "layers": []}
        tgs = gzip.compress(json.dumps(lottie).encode())
        events: list[tuple] = []

        class FakeAnim:
            def lottie_configure_model_cache_size(self, n):
                events.append(("cache", n))

            def lottie_animation_get_totalframe(self):
                return 1

            def lottie_animation_get_framerate(self):
                return 30

            def lottie_animation_get_size(self):
                return 64, 64

            def lottie_animation_render(self, frame_num=0, width=64, height=64):
                return bytes([0, 0, 255, 255] * (width * height))

            def lottie_animation_destroy(self):
                events.append(("destroy",))

        fake_mod = SimpleNamespace(LottieAnimation=SimpleNamespace(from_data=lambda _s: FakeAnim()))
        with mock.patch.dict(sys.modules, {"rlottie_python": fake_mod}):
            out = stickers.tgs_to_wechat_gif(tgs, None)
        self.assertTrue(out.startswith(stickers.PNG_MAGIC))
        self.assertEqual(events, [("cache", 0), ("destroy",)])

    def test_mem_trim_rate_limiting(self):
        calls: list[int] = []
        with mock.patch.object(mem, "_get_malloc_trim", return_value=lambda pad: (calls.append(pad) or 1)), \
             mock.patch.object(mem, "_LAST_TRIM", None), \
             mock.patch.object(mem, "_TRIM_IN_FLIGHT", False), \
             mock.patch.object(mem.time, "monotonic", side_effect=[12.0, 20.0]):
            self.assertTrue(mem.maybe_trim_memory(min_interval=60.0, collect=False))
            self.assertFalse(mem.maybe_trim_memory(min_interval=60.0, collect=False))
            self.assertEqual(calls, [0])

    def test_mem_trim_async_runs_off_event_loop(self):
        import threading

        main_tid = threading.get_ident()
        trim_tids: list[int] = []

        def fake_malloc_trim(_pad: int) -> int:
            trim_tids.append(threading.get_ident())
            return 1

        async def _run() -> None:
            with mock.patch.object(mem, "_get_malloc_trim", return_value=fake_malloc_trim), \
                 mock.patch.object(mem, "_LAST_TRIM", None), \
                 mock.patch.object(mem, "_TRIM_IN_FLIGHT", False):
                res1 = await mem.maybe_trim_memory_async(min_interval=60.0, collect=False)
                res2 = await mem.maybe_trim_memory_async(min_interval=60.0, collect=False)
                self.assertTrue(res1)
                self.assertFalse(res2)

        asyncio.run(_run())
        self.assertEqual(len(trim_tids), 1)
        self.assertNotEqual(trim_tids[0], main_tid)


class TelethonStubAndSlimmerTests(unittest.TestCase):
    @staticmethod
    def _run_py_json(script: str, *, extra_env: dict[str, str] | None = None, flags: tuple[str, ...] = ()) -> dict:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            [sys.executable, *flags, "-"],
            input=script,
            capture_output=True,
            text=True,
            env=env,
        )
        if res.returncode != 0:
            raise AssertionError(f"Subprocess failed ({res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        return json.loads(res.stdout.strip().splitlines()[-1])

    def test_botonly_telethon_stub_skips_real_telethon_forwards_message_and_reduces_heap(self):
        stock = self._run_py_json(
            "import gc, json, tracemalloc\n"
            "tracemalloc.start()\n"
            "import bridge.core\n"
            "gc.collect()\n"
            "cur, _ = tracemalloc.get_traced_memory()\n"
            "print(json.dumps({'cur': cur}))\n"
        )
        botonly = self._run_py_json(
            "import asyncio, gc, json, sys, tempfile, tracemalloc\n"
            "from pathlib import Path\n"
            "import httpx\n"
            "tracemalloc.start()\n"
            "from bridge.tgstub import install_botonly_telethon_stub\n"
            "installed = install_botonly_telethon_stub()\n"
            "import bridge.core as core\n"
            "from bridge import botapi, tghtml\n"
            "from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig\n"
            "from telethon import Button, errors, types\n"
            "gc.collect()\n"
            "cur, _ = tracemalloc.get_traced_memory()\n"
            "plain, ents = tghtml.HTML.parse('<b>Hi</b> <a href=\"https://example.com\">url</a> <tg-time unix=\"1700000000\" format=\"t\">now</tg-time>')\n"
            "rendered = tghtml.HTML.unparse(plain, ents)\n"
            "chunks = tghtml.split_html('<b>Hello</b> world', limit=100)\n"
            "kb = botapi.serialize_buttons([[Button.inline('OK', b'ok'), Button.url('Link', 'https://example.com')]])\n"
            "# Dynamic fallback attributes on stub types & errors must never raise AttributeError.\n"
            "dyn_t = types.FutureUnseenType(foo=123)\n"
            "dyn_e = errors.FutureUnseenError(request=None, message='FUTURE')\n"
            "sent_calls = []\n"
            "def handler(req: httpx.Request) -> httpx.Response:\n"
            "    if req.url.path.endswith('/sendMessage'):\n"
            "        body = json.loads(req.content.decode('utf-8'))\n"
            "        sent_calls.append(body)\n"
            "        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 77, 'date': 1700000000, 'chat': {'id': body['chat_id'], 'type': 'supergroup'}, 'text': body['text']}})\n"
            "    return httpx.Response(200, json={'ok': True, 'result': {}})\n"
            "async def run_fwd():\n"
            "    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:\n"
            "        cfg = Config(\n"
            "            WeChatConfig(token='tok'),\n"
            "            TelegramConfig(api_id=0, api_hash='', bot_token='1:abc'),\n"
            "            BridgeConfig(mode='topics', forum_chat=-1001234567890),\n"
            "            Path(tmp) / 'config.toml',\n"
            "        )\n"
            "        b = core.Bridge(cfg)\n"
            "        try:\n"
            "            b.owner_id = 12345\n"
            "            b.tg_ready.set()\n"
            "            b.wx_ready = True\n"
            "            b.forum_chat = -1001234567890\n"
            "            b.bot._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))\n"
            "            b.bot._external_http = False\n"
            "            b.store.link_topic('wxid_alice', -1001234567890, 5, 'Alice')\n"
            "            msg_obj = {'threadId': 'wxid_alice', 'id': 'm1', 'serverId': 's1', 'type': 1, 'direction': 'incoming', 'senderId': 'wxid_alice', 'body': 'hello botonly', 'timestamp': 1700000000}\n"
            "            async def fake_message(_mid): return msg_obj\n"
            "            async def fake_thread(_tid): return {'id': _tid, 'kind': 'direct', 'name': 'Alice'}\n"
            "            async def fake_contact(_cid): return {'remark': 'Alice', 'nickname': 'Alice'}\n"
            "            b.wx.message = fake_message\n"
            "            b.wx.thread = fake_thread\n"
            "            b.wx.contact = fake_contact\n"
            "            await b.on_wx_message('m1', 'live')\n"
            "        finally:\n"
            "            await b.bot.disconnect()\n"
            "            await b.close()\n"
            "asyncio.run(run_fwd())\n"
            "print(json.dumps({\n"
            "    'installed': installed,\n"
            "    'cur': cur,\n"
            "    'alltlobjects_loaded': 'telethon.tl.alltlobjects' in sys.modules,\n"
            "    'aiohttp_loaded': 'aiohttp' in sys.modules,\n"
            "    'pil_loaded': 'PIL' in sys.modules,\n"
            "    'cryptg_loaded': 'cryptg' in sys.modules,\n"
            "    'plain': plain,\n"
            "    'ents_len': len(ents),\n"
            "    'rendered_has_time': '<tg-time' in rendered,\n"
            "    'chunks': chunks,\n"
            "    'kb_ok': kb == {'inline_keyboard': [[{'text': 'OK', 'callback_data': 'ok'}, {'text': 'Link', 'url': 'https://example.com'}]]},\n"
            "    'dyn_ok': dyn_t.foo == 123 and isinstance(dyn_e, errors.RPCError),\n"
            "    'sent_count': len(sent_calls),\n"
            "    'sent_text': sent_calls[0]['text'] if sent_calls else '',\n"
            "}))\n"
        )
        self.assertTrue(botonly["installed"])
        self.assertFalse(botonly["alltlobjects_loaded"])
        self.assertFalse(botonly["aiohttp_loaded"])
        self.assertFalse(botonly["pil_loaded"])
        self.assertFalse(botonly["cryptg_loaded"])
        self.assertEqual(botonly["plain"], "Hi url now")
        self.assertEqual(botonly["ents_len"], 3)
        self.assertTrue(botonly["rendered_has_time"])
        self.assertEqual(botonly["chunks"], ["<b>Hello</b> world"])
        self.assertTrue(botonly["kb_ok"])
        self.assertTrue(botonly["dyn_ok"])
        self.assertEqual(botonly["sent_count"], 1)
        self.assertIn("hello botonly", botonly["sent_text"])
        # Bot-only stub saves well over 15 MiB of traced Python heap compared to stock Telethon.
        saved_mib = (stock["cur"] - botonly["cur"]) / (1024 * 1024)
        self.assertGreater(saved_mib, 15.0, f"Expected >15 MiB savings, got {saved_mib:.2f} MiB")

    def test_mtproto_optional_import_suppressor_defers_aiohttp_and_pil(self):
        out = self._run_py_json(
            "import io, json, sys\n"
            "from bridge.tgstub import suppress_telethon_optional_imports\n"
            "with suppress_telethon_optional_imports(allow_aiohttp=False):\n"
            "    import telethon\n"
            "    import bridge.core\n"
            "before_aiohttp = 'aiohttp' in sys.modules\n"
            "before_pil = 'PIL' in sys.modules\n"
            "import telethon.client.uploads as uploads\n"
            "# Non-image call does not load PIL.\n"
            "uploads._resize_photo_if_needed(io.BytesIO(b'x'), False)\n"
            "after_non_image_pil = 'PIL' in sys.modules\n"
            "# Image call lazily loads PIL on demand.\n"
            "uploads._resize_photo_if_needed(io.BytesIO(b'not-a-valid-image'), True)\n"
            "after_image_pil = 'PIL' in sys.modules and uploads.PIL is not None\n"
            "print(json.dumps({\n"
            "    'before_aiohttp': before_aiohttp,\n"
            "    'before_pil': before_pil,\n"
            "    'after_non_image_pil': after_non_image_pil,\n"
            "    'after_image_pil': after_image_pil,\n"
            "}))\n"
        )
        self.assertFalse(out["before_aiohttp"])
        self.assertFalse(out["before_pil"])
        self.assertFalse(out["after_non_image_pil"])
        self.assertTrue(out["after_image_pil"])

    def test_slim_telethon_tree_prunes_unused_requests_and_errors_and_reduces_heap(self):
        import telethon
        from bridge._slim_telethon import slim_telethon_tree

        root = Path(__file__).resolve().parent.parent
        stock = self._run_py_json(
            "import gc, json, tracemalloc\n"
            "import telethon.tl.types as tt\n"
            "stock_types = len([n for n in dir(tt) if n[0].isupper()])\n"
            "tracemalloc.start()\n"
            "import bridge.core\n"
            "gc.collect()\n"
            "cur, _ = tracemalloc.get_traced_memory()\n"
            "print(json.dumps({'cur': cur, 'stock_types': stock_types}))\n"
        )
        # Measure clean baseline with tracemalloc started before telethon import.
        stock_full = self._run_py_json(
            "import gc, json, tracemalloc\n"
            "tracemalloc.start()\n"
            "import bridge.core\n"
            "gc.collect()\n"
            "cur, _ = tracemalloc.get_traced_memory()\n"
            "print(json.dumps({'cur': cur}))\n"
        )

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp_telethon = Path(tmp) / "telethon"
            shutil.copytree(Path(telethon.__file__).parent, tmp_telethon)
            stats = slim_telethon_tree(tmp_telethon, [root / "bridge"])
            self.assertGreater(stats["requests_pruned"], 500)
            self.assertEqual(stats["alltlobjects_pruned"], stats["requests_pruned"])
            self.assertGreater(stats["errors_pruned"], 300)
            self.assertGreater(stats["types_lazy"], 1000)
            self.assertGreater(stats["types_shards"], 10)
            self.assertEqual(stats["downloads_patched"], 1)
            self.assertEqual(stats["uploads_patched"], 1)

            slim = self._run_py_json(
                f"import gc, json, sys, tracemalloc\n"
                f"sys.path.insert(0, {tmp!r})\n"
                "tracemalloc.start()\n"
                "import telethon\n"
                "import bridge.core\n"
                "import telethon.errors as te\n"
                "import telethon.hints as th\n"
                "import telethon.tl.alltlobjects as alltl\n"
                "import telethon.tl.types as tt\n"
                "from telethon.extensions import BinaryReader\n"
                "from types import SimpleNamespace\n"
                "gc.collect()\n"
                "cur, _ = tracemalloc.get_traced_memory()\n"
                "lazy_at_startup = [m for m in sys.modules if 'telethon.tl.types._lazy.' in m]\n"
                "slim_types = len([n for n in dir(tt) if n[0].isupper()])\n"
                "err = te.rpc_message_to_error(SimpleNamespace(error_code=400, error_message='ABOUT_TOO_LONG'), object())\n"
                "fw = te.rpc_message_to_error(SimpleNamespace(error_code=420, error_message='FLOOD_WAIT_17'), object())\n"
                "# Cold wire deserialization via BinaryReader + tlobjects.get()\n"
                "cold_cid = 0x5f32df20  # types.storage.FileUnknown (0-arg cold constructor) or dynamic pick\n"
                "picked_cid = next(iter(alltl._LAZY_TLOBJECTS))\n"
                "picked_cls = alltl.tlobjects.get(picked_cid)\n"
                "picked_mod_ok = picked_cls.__module__.startswith('telethon.tl.types') and '._lazy' not in picked_cls.__module__\n"
                "# Cold submodule attribute access + round-trip BinaryReader deserialization\n"
                "pf_cls = tt.payments.PaymentReceipt\n"
                "raw_ap = bytes(tt.AccessPointRule(phone_prefix_rules='1', dc_id=2, ips=[]))\n"
                "decoded_ap = BinaryReader(raw_ap).tgread_object()\n"
                "roundtrip_ok = type(decoded_ap) is tt.AccessPointRule and decoded_ap.dc_id == 2\n"
                "# Lazy Type* alias and runtime isinstance check (used in telethon/client/uploads.py)\n"
                "entity_isinstance_ok = isinstance(tt.MessageEntityBold(0, 4), tt.TypeMessageEntity)\n"
                "hints_ok = th.EntityLike is not None and th.TotalList is telethon.helpers.TotalList\n"
                "print(json.dumps({\n"
                "    'cur': cur,\n"
                "    'lazy_at_startup': lazy_at_startup,\n"
                "    'slim_types': slim_types,\n"
                "    'from_tmp': str(telethon.__file__).startswith(sys.path[0]),\n"
                "    'aiohttp_loaded': 'aiohttp' in sys.modules,\n"
                "    'pil_loaded': 'PIL' in sys.modules,\n"
                "    'pruned_err_ok': isinstance(err, te.BadRequestError) and err.message == 'ABOUT_TOO_LONG',\n"
                "    'capture_err_ok': isinstance(fw, te.FloodWaitError) and fw.seconds == 17,\n"
                "    'picked_ok': picked_cls is not None and picked_cls.CONSTRUCTOR_ID == picked_cid and picked_mod_ok,\n"
                "    'submod_ok': pf_cls.__name__ == 'PaymentReceipt' and pf_cls.__module__ == 'telethon.tl.types.payments',\n"
                "    'roundtrip_ok': roundtrip_ok,\n"
                "    'entity_isinstance_ok': entity_isinstance_ok,\n"
                "    'hints_ok': hints_ok,\n"
                "}))\n"
            )
            self.assertTrue(slim["from_tmp"])
            self.assertEqual(slim["lazy_at_startup"], [])
            self.assertEqual(slim["slim_types"], stock["stock_types"])
            self.assertFalse(slim["aiohttp_loaded"])
            self.assertFalse(slim["pil_loaded"])
            self.assertTrue(slim["pruned_err_ok"])
            self.assertTrue(slim["capture_err_ok"])
            self.assertTrue(slim["picked_ok"])
            self.assertTrue(slim["submod_ok"])
            self.assertTrue(slim["roundtrip_ok"])
            self.assertTrue(slim["entity_isinstance_ok"])
            self.assertTrue(slim["hints_ok"])
            saved_mib = (stock_full["cur"] - slim["cur"]) / (1024 * 1024)
            self.assertGreater(saved_mib, 12.0, f"Expected >12 MiB savings from slimmer, got {saved_mib:.2f} MiB")

    def test_no_bare_asserts_in_owned_runtime_modules(self):
        root = Path(__file__).resolve().parent.parent / "bridge"
        owned = (
            "__main__.py",
            "core.py",
            "store.py",
            "mem.py",
            "tgstub.py",
            "_slim_telethon.py",
            "_article_worker.py",
            "article.py",
            "botapi.py",
            "wechat.py",
            "tgtransfer.py",
            "stickers.py",
            "login.py",
            "red_packets.py",
        )
        found: list[str] = []
        for name in owned:
            tree = ast.parse((root / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    found.append(f"{name}:{node.lineno}")
        self.assertEqual(found, [], f"Bare asserts found in -OO-hardened modules: {found}")


if __name__ == "__main__":
    unittest.main()
