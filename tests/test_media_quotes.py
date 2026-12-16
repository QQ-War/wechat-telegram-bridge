"""Tests for bidirectional media/voice/sticker/batch quote replies (agent-wechat >= 4.9.0, #1286/#1293/#1302)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import MEDIA_REASONS, quote_has_embedded_content, quote_inline_text, quote_msg_summary
from bridge.wechat import IMAGE, STICKER, VIDEO, VOICE, Media, WeChatClient, WeChatError
from tests.fakes import ACC, FakeBot, FakeDaemon, FakeUser, _png, _webp, tg_event


def _tg_reply_media_event(
    chat_id: int,
    msg_id: int,
    *,
    kind: str = "photo",
    caption: str = "",
    reply_to: int | None = None,
    grouped_id: int | str | None = None,
    filename: str | None = None,
):
    if kind == "photo":
        raw = _png(64, 64, (msg_id % 255, 100, 180))
        mime = "image/jpeg"
        fname = filename or "photo.jpg"
    elif kind == "video":
        raw = b"\x00\x00\x00\x18ftypmp42"
        mime = "video/mp4"
        fname = filename or "clip.mp4"
    elif kind == "voice":
        raw = b"OggS\x00\x02" + b"\x00" * 32
        mime = "audio/ogg"
        fname = filename or "voice.ogg"
    elif kind == "sticker":
        raw = _webp()
        mime = "image/webp"
        fname = filename or "sticker.webp"
    else:
        raw = b"%PDF-1.4\nhello"
        mime = "application/pdf"
        fname = filename or "report.pdf"

    async def download_media(file=bytes):
        if file is bytes:
            return raw
        if isinstance(file, str):
            with open(file, "wb") as fp:
                fp.write(raw)
            return file
        return raw

    msg = SimpleNamespace(
        id=msg_id,
        message=caption,
        date=1700000000 + msg_id,
        fwd_from=None,
        action=None,
        via_bot_id=None,
        media=SimpleNamespace(_kind=kind, document=SimpleNamespace(id=9000 + msg_id)),
        photo=(kind == "photo"),
        video=(kind == "video"),
        video_note=False,
        voice=(kind == "voice"),
        sticker=(kind == "sticker"),
        gif=False,
        grouped_id=grouped_id,
        entities=[],
        _media_uid=f"uid-{msg_id}",
        reply_to=SimpleNamespace(reply_to_msg_id=reply_to) if reply_to else None,
        file=SimpleNamespace(size=len(raw), mime_type=mime, name=fname, ext="." + fname.rsplit(".", 1)[-1]),
        client=None,
        download_media=download_media,
    )
    return SimpleNamespace(message=msg, chat_id=chat_id, sender_id=4242)


class WeChatQuotedMediaClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.daemon = FakeDaemon()
        self.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await self.wx.http.aclose()
        self.wx.http = self.http

    async def asyncTearDown(self):
        await self.http.aclose()

    async def test_send_media_sticker_and_batch_attach_quote_and_reuse_source_ids(self):
        q_both = {"messageId": "m1", "serverId": "101"}
        q_mid_only = {"messageId": "m2"}
        q_sid_only = {"serverId": "103"}

        # send_media with pre-uploaded source_id skips extra upload
        up = await self.wx.upload_media(Media(_png(), "image/png", "p.png"))
        res_img = await self.wx.send_media("wxid_alice", "image", Media(_png(), "image/png", "p.png"), "k-img", q_both, source_id=up["id"])
        self.assertEqual(res_img["state"], "accepted")
        self.assertEqual(len(self.daemon.uploads), 1)
        self.assertEqual(self.daemon.sends[-1][0]["quote"], q_both)
        self.assertEqual(self.daemon.sends[-1][0]["sourceId"], up["id"])

        # send_media voice with messageId-only quote (#1302)
        res_voice = await self.wx.send_media("wxid_alice", "voice", Media(b"OggS", "audio/ogg", "v.ogg"), "k-voice", q_mid_only)
        self.assertEqual(res_voice["state"], "accepted")
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "voice")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], q_mid_only)

        # send_sticker with serverId-only quote (#1302)
        res_st = await self.wx.send_sticker("wxid_alice", Media(b"GIF89a", "image/gif", "s.gif"), "k-st", q_sid_only)
        self.assertEqual(res_st["state"], "available")
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "sticker")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], q_sid_only)

        # send_media_batch with pre-uploaded source_ids + quote
        u1 = await self.wx.upload_media(Media(_png(), "image/png", "1.png"))
        u2 = await self.wx.upload_media(Media(_png(), "image/png", "2.png"))
        n_up_before = len(self.daemon.uploads)
        batch_items = [
            ("image", Media(_png(), "image/png", "1.png")),
            ("image", Media(_png(), "image/png", "2.png")),
        ]
        res_b = await self.wx.send_media_batch(
            "wxid_alice", batch_items, "k-batch", quote_ref=q_both, source_ids=[u1["id"], u2["id"]],
        )
        self.assertEqual(res_b["state"], "succeeded")
        self.assertEqual(len(self.daemon.uploads), n_up_before)
        self.assertEqual(self.daemon.sends[-1][0]["quote"], q_both)

    async def test_send_file_with_quote_rejected_by_daemon(self):
        with self.assertRaises(WeChatError) as ctx:
            await self.wx.send_media(
                "wxid_alice", "file", Media(b"pdf", "application/pdf", "a.pdf"), "k-file", {"serverId": "101"},
            )
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "unsupported_quote_send_kind")


class FormattingMediaQuoteTests(unittest.TestCase):
    def test_quote_has_embedded_content_distinguishes_attribution_only(self):
        self.assertFalse(quote_has_embedded_content({
            "serverId": "5001", "type": 1, "state": "missing", "senderId": "wxid_alice", "direction": "incoming",
        }))
        self.assertFalse(quote_has_embedded_content({"serverId": "5001", "type": 10000, "state": "recalled"}))
        self.assertFalse(quote_has_embedded_content({"senderName": "Bob", "type": 47}))
        self.assertTrue(quote_has_embedded_content({"embeddedText": "你好", "state": "embedded"}))
        self.assertTrue(quote_has_embedded_content({"embeddedImage": True, "type": 3, "state": "embedded"}))
        self.assertTrue(quote_has_embedded_content({"embeddedLink": {"title": "文章"}, "state": "embedded"}))
        self.assertTrue(quote_has_embedded_content({
            "embeddedSummary": {"kind": "red_packet", "greeting": "恭喜发财"}, "state": "embedded",
        }))

    def test_quote_inline_text_and_msg_summary_cover_recalled_and_new_types(self):
        self.assertEqual(quote_inline_text({"serverId": "5001", "type": 10000, "state": "recalled"}), "引用内容已撤回")
        self.assertEqual(quote_inline_text({"type": 1, "state": "missing"}), "[文字]")
        self.assertEqual(quote_inline_text({"type": 62, "state": "missing"}), "[视频]")
        self.assertEqual(quote_inline_text({"type": 50, "state": "missing"}), "[语音/视频通话]")
        self.assertEqual(quote_inline_text({"type": 42, "state": "missing"}), "[名片]")
        self.assertEqual(quote_inline_text({"type": 49, "appMessageType": 3}), "[音乐]")
        self.assertEqual(quote_inline_text({"type": 49, "appMessageType": 4}), "[视频链接]")
        self.assertEqual(quote_inline_text({"type": 49, "appMessageType": 87}), "[群公告]")
        self.assertEqual(quote_msg_summary({"type": 1, "body": "x", "recall": True}), "引用内容已撤回")
        self.assertEqual(quote_msg_summary({"type": 62}), "[视频]")
        for code in (
            "invalid_quote_reference",
            "invalid_quote_request",
            "unsupported_quote_send_kind",
            "unsupported_quote_type",
            "quote_content_unavailable",
            "quote_sender_unavailable",
            "quote_target_ambiguous",
            "quote_target_mismatch",
            "quote_target_unavailable",
        ):
            self.assertIn(code, MEDIA_REASONS)


class BidirectionalMediaQuoteBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_thread("12345@chatroom", "周末群", kind="group")
        self.daemon.add_contact("wxid_alice", "Alice")
        self.daemon.add_contact("wxid_bob", "Bob")
        self.daemon.group_members["12345@chatroom"] = [
            {"id": "wxid_alice", "displayName": "Alice", "roomDisplayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob", "roomDisplayName": "Bob"},
        ]

        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self.tmp.name, mode="groups", sync_avatar=False),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.bot = FakeBot()
        self.bot.album_returns_list = True
        self.user = FakeUser()
        self.b = Bridge(cfg, bot_client=self.bot, user_client=self.user)
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=4242)
        self.b.owner_id = 4242
        self.b._bot_pair_wait = 0.0
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._read_retry_delays = ()
        await self.b.wx.resolve_account()
        self.b._tg_album_debounce = 0.02
        self.b._tg_album_max_wait = 0.2
        self.b._wx_group_idle = 0.03
        self.b._wx_group_max_wait = 0.25
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.b.store.link("12345@chatroom", -1002, "👥 周末群")

    async def asyncTearDown(self):
        await self._drain_bg()
        await self.b.wx.http.aclose()
        self.b.store.close()
        self.tmp.cleanup()

    async def _drain_bg(self) -> None:
        while True:
            pending = [t for t in list(self.b._bg_tasks) if not t.done()]
            if not pending:
                await asyncio.sleep(0)
                pending = [t for t in list(self.b._bg_tasks) if not t.done()]
                if not pending:
                    break
            await asyncio.gather(*pending, return_exceptions=True)

    async def _wx_event(self, mid: str, tid: str, direction: str = "incoming") -> None:
        await self.b.handle_event({
            "kind": "message.committed",
            "data": {"messageId": mid, "threadId": tid, "direction": direction, "origin": "live"},
        })

    # ------------------------------------------------------------------
    # Direction A: WeChat -> Telegram (#1286)
    # ------------------------------------------------------------------
    async def test_wx_media_replies_resolve_to_native_tg_reply_for_photo_video_voice_sticker(self):
        self.b.store.map_message(-1001, "bot", 301, "wxid_alice", "wx-orig-1", "5001")
        quote = {
            "serverId": "5001", "type": 1, "state": "missing",
            "senderId": "wxid_alice", "direction": "incoming",
        }

        # 1) Photo reply
        self.daemon.add_message("wx-p1", "wxid_alice", "", type_=IMAGE, server="5010", quote=quote)
        await self._wx_event("wx-p1", "wxid_alice")
        s_photo = self.bot.sent[-1]
        self.assertEqual(s_photo.kwargs["reply_to"], 301)
        self.assertIsNone(s_photo.kwargs.get("caption"))

        # 2) Video reply
        self.daemon.media["wx-v1"] = [{
            "id": "asset-wx-v1", "state": "available", "kind": "video",
            "variant": "normal", "actualVariant": "normal",
            "contentType": "video/mp4", "byteLength": 16, "filename": "v.mp4",
        }]
        self.daemon.media_bytes["asset-wx-v1"] = (b"\x00\x00\x00\x18ftypmp42", "video/mp4")
        self.daemon.add_message("wx-v1", "wxid_alice", "", type_=VIDEO, server="5011", quote=quote)
        await self._wx_event("wx-v1", "wxid_alice")
        s_video = self.bot.sent[-1]
        self.assertEqual(s_video.kwargs["reply_to"], 301)
        self.assertIsNone(s_video.kwargs.get("caption"))

        # 3) Voice reply
        self.daemon.media["wx-vo1"] = [{
            "id": "asset-wx-vo1", "state": "available", "kind": "voice",
            "variant": "normal", "actualVariant": "normal",
            "contentType": "audio/ogg", "byteLength": 16, "filename": "v.ogg",
        }]
        self.daemon.media_bytes["asset-wx-vo1"] = (b"OggS\x00\x02" + b"\x00" * 10, "audio/ogg")
        self.daemon.add_message("wx-vo1", "wxid_alice", "", type_=VOICE, server="5012", quote=quote)
        await self._wx_event("wx-vo1", "wxid_alice")
        s_voice = self.bot.sent[-1]
        self.assertEqual(s_voice.kwargs["reply_to"], 301)

        # 4) Sticker reply (direct chat -> sticker itself carries reply_to)
        self.daemon.media["wx-st1"] = [{
            "id": "asset-wx-st1", "state": "available", "kind": "sticker",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": 120, "filename": "s.png",
        }]
        self.daemon.media_bytes["asset-wx-st1"] = (_png(128, 128), "image/png")
        self.daemon.add_message("wx-st1", "wxid_alice", "", type_=STICKER, server="5013", quote=quote)
        await self._wx_event("wx-st1", "wxid_alice")
        s_sticker = self.bot.sent[-1]
        self.assertEqual(s_sticker.kwargs["reply_to"], 301)
        self.assertEqual(s_sticker.kwargs.get("mime_type"), "image/webp")

    async def test_wx_media_reply_fallback_resolves_sender_history_and_recalled_state(self):
        # 1) Unmapped original exists in daemon history -> resolve senderId & original text
        self.daemon.add_message(
            "wx-hist-1", "12345@chatroom", "今晚去吃火锅", type_=1,
            sender="wxid_alice", server="6001", direction="incoming",
        )
        self.daemon.add_message(
            "wx-img-fb1", "12345@chatroom", "", type_=IMAGE, sender="wxid_bob", server="6002",
            quote={
                "serverId": "6001", "type": 1, "state": "missing",
                "senderId": "wxid_alice", "direction": "incoming",
            },
        )
        await self._wx_event("wx-img-fb1", "12345@chatroom")
        s1 = self.bot.sent[-1]
        self.assertIsNone(s1.kwargs["reply_to"])
        self.assertEqual(s1.kwargs["caption"], "<b>Bob</b>：\n<blockquote>Alice：今晚去吃火锅</blockquote>")

        # 2) Unmapped outgoing original NOT in daemon history -> uses "我" + type label
        self.daemon.add_message(
            "wx-img-fb2", "12345@chatroom", "", type_=IMAGE, sender="wxid_bob", server="6003",
            quote={
                "serverId": "6999", "type": 1, "state": "missing",
                "senderId": self.daemon.self_wxid, "direction": "outgoing",
            },
        )
        await self._wx_event("wx-img-fb2", "12345@chatroom")
        s2 = self.bot.sent[-1]
        self.assertEqual(s2.kwargs["caption"], "<b>Bob</b>：\n<blockquote>我：[文字]</blockquote>")

        # 3) Recalled original (state == "recalled", type == 10000) -> clean recalled wording, no sender leak
        self.daemon.add_message(
            "wx-img-fb3", "12345@chatroom", "", type_=IMAGE, sender="wxid_bob", server="6004",
            quote={"serverId": "6888", "type": 10000, "state": "recalled"},
        )
        await self._wx_event("wx-img-fb3", "12345@chatroom")
        s3 = self.bot.sent[-1]
        self.assertEqual(s3.kwargs["caption"], "<b>Bob</b>：\n<blockquote>引用内容已撤回</blockquote>")

    async def test_wx_media_group_reply_attaches_native_tg_reply_and_fallback_caption(self):
        self.b.store.map_message(-1001, "bot", 320, "wxid_alice", "wx-orig-g", "7001")
        quote = {
            "serverId": "7001", "type": 1, "state": "missing",
            "senderId": "wxid_alice", "direction": "incoming",
        }
        self.daemon.add_message(
            "wx-mg-1", "wxid_alice", "", type_=IMAGE, server="7010",
            mediaGroup={"id": "grp-q", "count": 2}, quote=quote,
        )
        self.daemon.add_message(
            "wx-mg-2", "wxid_alice", "", type_=IMAGE, server="7011",
            mediaGroup={"id": "grp-q", "count": 2},
        )
        await self._wx_event("wx-mg-1", "wxid_alice")
        await self._wx_event("wx-mg-2", "wxid_alice")
        await self._drain_bg()

        self.assertEqual(len(self.bot.sent), 2)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent], [2, 2])
        self.assertEqual(self.bot.sent[0].kwargs["reply_to"], 320)

        # Unmapped quoted media group -> fallback blockquote caption on first item
        self.daemon.add_message(
            "wx-mg-fb-1", "wxid_alice", "", type_=IMAGE, server="7020",
            mediaGroup={"id": "grp-q-fb", "count": 2},
            quote={"serverId": "7999", "type": 10000, "state": "recalled"},
        )
        self.daemon.add_message(
            "wx-mg-fb-2", "wxid_alice", "", type_=IMAGE, server="7021",
            mediaGroup={"id": "grp-q-fb", "count": 2},
        )
        await self._wx_event("wx-mg-fb-1", "wxid_alice")
        await self._wx_event("wx-mg-fb-2", "wxid_alice")
        await self._drain_bg()

        self.assertEqual(len(self.bot.sent), 4)
        self.assertIsNone(self.bot.sent[2].kwargs["reply_to"])
        self.assertEqual(self.bot.sent[2].kwargs["caption"], "<blockquote>引用内容已撤回</blockquote>")

    # ------------------------------------------------------------------
    # Direction B: Telegram -> WeChat (#1293 & #1302)
    # ------------------------------------------------------------------
    async def test_tg_photo_video_voice_sticker_replies_carry_quote_and_leave_caption_unquoted(self):
        self.b.store.map_message(-1001, "user", 50, "wxid_alice", "wx-orig-50", "5001")
        expected_q = {"messageId": "wx-orig-50", "serverId": "5001"}

        # Photo without caption
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 101, kind="photo", reply_to=50))
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "image")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], expected_q)

        # Photo WITH caption -> photo carries quote, caption does NOT duplicate quote
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 102, kind="photo", caption="附言", reply_to=50))
        self.assertEqual(self.daemon.sends[-2][0]["kind"], "image")
        self.assertEqual(self.daemon.sends[-2][0]["quote"], expected_q)
        self.assertEqual(self.daemon.sends[-1][0]["text"], "附言")
        self.assertNotIn("quote", self.daemon.sends[-1][0])

        # Video reply
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 103, kind="video", reply_to=50))
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "video")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], expected_q)

        # Voice reply
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 104, kind="voice", reply_to=50))
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "voice")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], expected_q)

        # Sticker reply
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 105, kind="sticker", reply_to=50))
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "sticker")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], expected_q)

    async def test_tg_file_reply_never_quotes_file_and_places_quote_on_caption(self):
        self.b.store.map_message(-1001, "user", 51, "wxid_alice", "wx-orig-51", "5002")

        # File with caption -> file unquoted, caption quoted
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 111, kind="file", caption="请查收", reply_to=51))
        self.assertEqual(len(self.daemon.sends), 2)
        self.assertEqual(self.daemon.sends[0][0]["kind"], "file")
        self.assertNotIn("quote", self.daemon.sends[0][0])
        self.assertEqual(self.daemon.sends[1][0]["text"], "请查收")
        self.assertEqual(self.daemon.sends[1][0]["quote"], {"messageId": "wx-orig-51", "serverId": "5002"})

        # File without caption -> file sent cleanly unquoted
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 112, kind="file", reply_to=51))
        self.assertEqual(len(self.daemon.sends), 3)
        self.assertEqual(self.daemon.sends[2][0]["kind"], "file")
        self.assertNotIn("quote", self.daemon.sends[2][0])

    async def test_single_id_quote_references_for_text_and_media(self):
        # 1) messageId only (no serverId stored)
        self.b.store.map_message(-1001, "user", 60, "wxid_alice", "wx-only-mid", None)
        await self.b.on_tg_message(tg_event(-1001, 121, "文字单ID", reply_to=60))
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-only-mid"})

        await self.b.on_tg_message(_tg_reply_media_event(-1001, 122, kind="photo", reply_to=60))
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-only-mid"})

        # 2) serverId only (no wx_msg stored and not in daemon recent history)
        self.b.store.map_message(-1001, "user", 61, "wxid_alice", None, "99001")
        await self.b.on_tg_message(tg_event(-1001, 123, "服务端单ID", reply_to=61))
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"serverId": "99001"})

        await self.b.on_tg_message(_tg_reply_media_event(-1001, 124, kind="voice", reply_to=61))
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"serverId": "99001"})

    async def test_recalled_quote_target_falls_back_cleanly_reusing_upload(self):
        self.b.store.map_message(-1001, "user", 72, "wxid_alice", "wx-orig-72", "7009")
        self.daemon.media_quote_error = [(410, "message_recalled")]

        await self.b.on_tg_message(_tg_reply_media_event(-1001, 134, kind="photo", caption="附言不重复引用", reply_to=72))
        self.assertEqual(len(self.daemon.uploads), 1)
        self.assertEqual(self.daemon.sends[0][1], "tg--1001-134-plain")
        self.assertNotIn("quote", self.daemon.sends[0][0])
        # Target itself was recalled -> caption does not waste a doomed quote attempt
        self.assertNotIn("quote", self.daemon.sends[1][0])

        # Sticker quote target recalled -> reuses cached prep without re-preparing
        self.daemon.media_quote_error = [(410, "message_recalled")]
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 135, kind="sticker", reply_to=72))
        self.assertEqual(len(self.daemon.sticker_preparations), 1)
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "sticker")
        self.assertNotIn("quote", self.daemon.sends[-1][0])

    async def test_post_enqueue_quote_failure_retries_plain_and_server_5xx_releases_upload(self):
        self.b.store.map_message(-1001, "user", 73, "wxid_alice", "wx-orig-73", "7010")
        # 1) Job accepted then settles failed with quote_target_unavailable -> retries plain
        self.daemon.media_job_override = [{"state": "failed", "reason": "quote_target_unavailable"}]
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 136, kind="photo", reply_to=73))
        self.assertEqual(len(self.daemon.sends), 2)
        self.assertIn("quote", self.daemon.sends[0][0])
        self.assertNotIn("quote", self.daemon.sends[1][0])

        # 2) 503 error does NOT silently drop quote and releases the unused upload
        self.daemon.media_quote_error = (503, "transport_unavailable")
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 137, kind="photo", reply_to=73))
        self.assertEqual(len(self.daemon.sends), 2)
        self.assertEqual(len(self.daemon.released_uploads), 1)
        self.assertTrue(any("传输服务暂不可用" in (m.text or "") for m in self.bot.sent))

    async def test_tg_album_pure_reply_recalled_target_fallback_and_document_album_caption_quote(self):
        self.b.store.map_message(-1001, "user", 81, "wxid_alice", "wx-orig-81", "8002")

        # 1) Pure 2-item album reply without caption carries quote
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 151, kind="photo", grouped_id=9102, reply_to=81))
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 152, kind="photo", grouped_id=9102))
        await self._drain_bg()

        self.assertEqual(len(self.daemon.sends), 1)
        self.assertEqual(self.daemon.sends[0][0]["kind"], "media_batch")
        self.assertEqual(self.daemon.sends[0][0]["quote"], {"messageId": "wx-orig-81", "serverId": "8002"})

        # 2) 404 quote_target_unavailable on album retries unquoted reusing uploads
        n_up = len(self.daemon.uploads)
        self.daemon.media_quote_error = [(404, "quote_target_unavailable")]
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 153, kind="photo", grouped_id=9103, reply_to=81))
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 154, kind="photo", grouped_id=9103))
        await self._drain_bg()

        self.assertEqual(len(self.daemon.uploads), n_up + 2)
        self.assertEqual(len(self.daemon.sends), 2)
        self.assertEqual(self.daemon.sends[1][0]["kind"], "media_batch")
        self.assertNotIn("quote", self.daemon.sends[1][0])

        # 3) Document album + caption: files stay unquoted, caption carries quote
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 155, kind="file", filename="a.pdf", caption="两份文件", grouped_id=9104, reply_to=81))
        await self.b.on_tg_message(_tg_reply_media_event(-1001, 156, kind="file", filename="b.pdf", grouped_id=9104))
        await self._drain_bg()

        self.assertEqual([b["kind"] for b, _ in self.daemon.sends[2:4]], ["file", "file"])
        self.assertNotIn("quote", self.daemon.sends[2][0])
        self.assertNotIn("quote", self.daemon.sends[3][0])
        self.assertEqual(self.daemon.sends[4][0]["text"], "两份文件")
        self.assertEqual(self.daemon.sends[4][0]["quote"], {"messageId": "wx-orig-81", "serverId": "8002"})


if __name__ == "__main__":
    unittest.main()
