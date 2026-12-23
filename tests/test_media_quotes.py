"""Tests for bidirectional media/voice/sticker/batch quote replies (agent-wechat >= 4.9.0, #1286/#1293/#1302)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.botapi import BotIncomingMessage
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import (
    MEDIA_REASONS,
    quote_has_embedded_content,
    quote_inline_text,
    quote_msg_summary,
    quote_partial_text,
    resolve_partial_quote_selection,
)
from bridge.wechat import APP, APP_QUOTE, IMAGE, STICKER, VIDEO, VOICE, Media, WeChatClient, WeChatError
from tests.fakes import ACC, FakeBot, FakeDaemon, FakeUser, _png, _webp, tg_event


def _tg_reply_media_event(
    chat_id: int,
    msg_id: int,
    *,
    kind: str = "photo",
    caption: str = "",
    reply_to: int | None = None,
    quote_text: str | None = None,
    quote_offset: int | None = None,
    reply_to_text: str | None = None,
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

    reply_obj = (
        SimpleNamespace(
            reply_to_msg_id=reply_to,
            quote=bool(quote_text),
            quote_text=quote_text,
            quote_offset=quote_offset,
        )
        if reply_to else None
    )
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
        _reply_to_text=reply_to_text,
        reply_to=reply_obj,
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
            "invalid_quote_partial_text",
            "quote_partial_text_ambiguous",
            "quote_partial_text_not_found",
            "quote_partial_text_unsupported",
        ):
            self.assertIn(code, MEDIA_REASONS)

    def test_partial_quote_formatting_and_embedded_content_detection(self):
        self.assertEqual(
            quote_partial_text({"partial": {"text": "吃火锅", "truncatedBefore": True, "truncatedAfter": True}}),
            "…吃火锅…",
        )
        self.assertEqual(
            quote_partial_text({"partial": {"text": "开头", "truncatedBefore": False, "truncatedAfter": True}}),
            "开头…",
        )
        self.assertEqual(
            quote_partial_text({"partial": {"text": "结尾", "truncatedBefore": True, "truncatedAfter": False}}),
            "…结尾",
        )
        # Recalled hides partial excerpt
        recalled_q = {
            "serverId": "5001", "type": 10000, "state": "recalled",
            "partial": {"text": "不应泄露", "truncatedBefore": True, "truncatedAfter": True},
        }
        self.assertEqual(quote_partial_text(recalled_q), "")
        self.assertFalse(quote_has_embedded_content(recalled_q))
        self.assertEqual(quote_inline_text(recalled_q), "引用内容已撤回")

        # Compact media reply (`state="missing"`) with partial excerpt counts as embedded content
        media_partial = {
            "serverId": "5002", "type": 1, "state": "missing", "senderId": "wxid_alice",
            "partial": {"text": "局部摘录", "truncatedBefore": True, "truncatedAfter": False},
        }
        self.assertTrue(quote_has_embedded_content(media_partial))
        self.assertEqual(quote_inline_text(media_partial), "…局部摘录")

        # Text reply prefers verified partial excerpt over full embeddedText
        text_partial = {
            "serverId": "5003", "type": 1, "state": "embedded",
            "embeddedText": "整段很长的原消息内容",
            "partial": {"text": "原消息", "truncatedBefore": True, "truncatedAfter": True},
        }
        self.assertEqual(quote_inline_text(text_partial), "…原消息…")

    def test_resolve_partial_quote_selection_alignment_and_disambiguation(self):
        orig = {"type": 1, "body": "今天天气不错，晚上去吃火锅吧"}
        self.assertEqual(resolve_partial_quote_selection(orig, "晚上去吃火锅"), {"text": "晚上去吃火锅"})
        # Whole message downgrades to None (whole-message quote)
        self.assertIsNone(resolve_partial_quote_selection(orig, "今天天气不错，晚上去吃火锅吧"))
        # Non-matching text (e.g. TG sender header) downgrades cleanly
        self.assertIsNone(resolve_partial_quote_selection(orig, "Alice："))
        # Recalled or non-text message downgrades cleanly
        self.assertIsNone(resolve_partial_quote_selection({"type": 1, "body": "hello world", "recall": True}, "hello"))
        self.assertIsNone(resolve_partial_quote_selection({"type": IMAGE, "body": "hello world"}, "hello"))

        # Repeated substring disambiguation with group header + astral emoji UTF-16 offset
        rep_orig = {"type": 1, "body": "🔥 ok 🔥 ok"}
        # Without offset, repeated substring is ambiguous -> safe downgrade to None
        self.assertIsNone(resolve_partial_quote_selection(rep_orig, "ok"))
        # "Alice：\n" (7 UTF-16) + "🔥 ok 🔥 " (2+1+2+1+2+1 = 9 UTF-16) = 16 UTF-16
        self.assertEqual(
            resolve_partial_quote_selection(
                rep_orig, "ok", tg_quote_offset=16, tg_reply_text="Alice：\n🔥 ok 🔥 ok",
            ),
            {"text": "ok", "occurrence": 1},
        )
        # First occurrence at offset 7 + 2 + 1 = 10
        self.assertEqual(
            resolve_partial_quote_selection(
                rep_orig, "ok", tg_quote_offset=10, tg_reply_text="Alice：\n🔥 ok 🔥 ok",
            ),
            {"text": "ok", "occurrence": 0},
        )

        # Overlapping occurrences match agent-wechat's character-step scanner ("aa" in "aaa")
        self.assertEqual(
            resolve_partial_quote_selection({"type": 1, "body": "aaa"}, "aa", tg_quote_offset=1, tg_reply_text="aaa"),
            {"text": "aa", "occurrence": 1},
        )

        # WeChat emoji codes ([呲牙]) & CRLF align back to raw source slice in canonical WeChat text
        emoji_orig = {"type": 1, "body": "第一行\r\n哈哈 [呲牙] 今晚吃火锅"}
        self.assertEqual(
            resolve_partial_quote_selection(emoji_orig, "第一行\n哈哈 😁"),
            {"text": "第一行\r\n哈哈 [呲牙]"},
        )

        # Repeated WeChat emoji aligned via offset
        rep_emoji_orig = {"type": 1, "body": "左 [呲牙] 中 [呲牙] 右"}
        # Rendered: "左 😁 中 😁 右"; UTF-16: 左(1)+space(1)+😁(2)+space(1)+中(1)+space(1) = 7
        self.assertEqual(
            resolve_partial_quote_selection(
                rep_emoji_orig, "😁", tg_quote_offset=7, tg_reply_text="左 😁 中 😁 右",
            ),
            {"text": "[呲牙]", "occurrence": 1},
        )

        # 49/57 nested quote reply and 49/87 group announcement are supported
        self.assertEqual(
            resolve_partial_quote_selection({"type": APP, "appMessageType": APP_QUOTE, "body": "回复内容片段"}, "内容"),
            {"text": "内容"},
        )
        self.assertEqual(
            resolve_partial_quote_selection(
                {"type": APP, "appMessageType": 87, "summary": {"kind": "group_announcement", "text": "明早九点开会"}},
                "九点开会",
            ),
            {"text": "九点开会"},
        )

        # Forbidden control characters or > 16 KiB UTF-8 are rejected
        self.assertIsNone(resolve_partial_quote_selection({"type": 1, "body": "a\x00bc"}, "a\x00b"))
        huge = "中" * 6000  # 18000 UTF-8 bytes
        self.assertIsNone(resolve_partial_quote_selection({"type": 1, "body": huge + "x"}, huge))

    def test_bot_message_parses_partial_quote_in_groups_and_topics(self):
        # Regular group reply with Bot API `quote`
        m = BotIncomingMessage(None, {
            "message_id": 200,
            "chat": {"id": -1001, "type": "supergroup"},
            "from": {"id": 42},
            "text": "同意这一点",
            "reply_to_message": {"message_id": 50, "text": "Alice：\n第一句，第二句，第二句"},
            "quote": {"text": "第二句", "position": 15, "is_manual": True},
        })
        self.assertEqual(m.reply_to.reply_to_msg_id, 50)
        self.assertTrue(m.reply_to.quote)
        self.assertEqual(m.reply_to.quote_text, "第二句")
        self.assertEqual(m.reply_to.quote_offset, 15)
        self.assertEqual(m._reply_to_text, "Alice：\n第一句，第二句，第二句")

        # Forum topic reply with Bot API `quote`
        tm = BotIncomingMessage(None, {
            "message_id": 201,
            "chat": {"id": -1002, "type": "supergroup"},
            "from": {"id": 42},
            "is_topic_message": True,
            "message_thread_id": 10,
            "text": "回复局部",
            "reply_to_message": {"message_id": 55, "caption": "图片说明文字"},
            "quote": {"text": "说明", "position": 2},
        })
        self.assertTrue(tm.reply_to.forum_topic)
        self.assertEqual(tm.reply_to.reply_to_msg_id, 55)
        self.assertEqual(tm.reply_to.reply_to_top_id, 10)
        self.assertEqual(tm.reply_to.quote_text, "说明")
        self.assertEqual(tm.reply_to.quote_offset, 2)
        self.assertEqual(tm._reply_to_text, "图片说明文字")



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

    # ------------------------------------------------------------------
    # Partial-text quoted replies (agent-wechat >= 4.14.0, #1368)
    # ------------------------------------------------------------------
    async def test_wx_partial_quotes_render_excerpt_for_mapped_and_unmapped_text_media_sticker_and_album(self):
        self.b.store.map_message(-1001, "bot", 401, "wxid_alice", "wx-p-orig", "9001")
        partial_mid = {"text": "晚上[呲牙]吃火锅", "truncatedBefore": True, "truncatedAfter": True}

        # 1) Mapped 49/57 text partial quote -> keeps native reply_to AND shows blockquote excerpt with emoji
        self.daemon.add_message(
            "wx-pt-1", "wxid_alice", "我准时到", type_=APP, appMessageType=APP_QUOTE, server="9010",
            quote={
                "serverId": "9001", "type": 1, "state": "embedded",
                "senderName": "Alice", "embeddedText": "今天天气真好，晚上[呲牙]吃火锅吧！",
                "partial": partial_mid,
            },
        )
        await self._wx_event("wx-pt-1", "wxid_alice")
        s_text = self.bot.sent[-1]
        self.assertEqual(s_text.kwargs["reply_to"], 401)
        self.assertEqual(s_text.text, "<blockquote>…晚上😁吃火锅…</blockquote>我准时到")

        # 2) Mapped photo compact partial reply -> keeps reply_to AND puts excerpt in caption
        self.daemon.add_message(
            "wx-pt-img", "wxid_alice", "", type_=IMAGE, server="9011",
            quote={
                "serverId": "9001", "type": 1, "state": "missing",
                "senderId": "wxid_alice", "direction": "incoming",
                "partial": partial_mid,
            },
        )
        await self._wx_event("wx-pt-img", "wxid_alice")
        s_img = self.bot.sent[-1]
        self.assertEqual(s_img.kwargs["reply_to"], 401)
        self.assertEqual(s_img.kwargs["caption"], "<blockquote>…晚上😁吃火锅…</blockquote>")

        # 3) Mapped sticker compact partial reply -> sends excerpt caption replying to original, then sticker
        self.daemon.media["wx-pt-st"] = [{
            "id": "asset-wx-pt-st", "state": "available", "kind": "sticker",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": 120, "filename": "s.png",
        }]
        self.daemon.media_bytes["asset-wx-pt-st"] = (_png(128, 128), "image/png")
        self.daemon.add_message(
            "wx-pt-st", "wxid_alice", "", type_=STICKER, server="9012",
            quote={
                "serverId": "9001", "type": 1, "state": "missing",
                "senderId": "wxid_alice", "direction": "incoming",
                "partial": {"text": "吃火锅", "truncatedBefore": True, "truncatedAfter": False},
            },
        )
        await self._wx_event("wx-pt-st", "wxid_alice")
        self.assertEqual(self.bot.sent[-2].kwargs["reply_to"], 401)
        self.assertEqual(self.bot.sent[-2].text, "<blockquote>…吃火锅</blockquote>")
        self.assertEqual(self.bot.sent[-1].kwargs.get("mime_type"), "image/webp")

        # 4) Mapped WeChat media group partial reply -> keeps reply_to AND puts excerpt on album caption
        self.daemon.add_message(
            "wx-pt-mg1", "wxid_alice", "", type_=IMAGE, server="9020",
            mediaGroup={"id": "grp-pt", "count": 2},
            quote={
                "serverId": "9001", "type": 1, "state": "missing",
                "senderId": "wxid_alice", "direction": "incoming",
                "partial": {"text": "吃火锅", "truncatedBefore": True, "truncatedAfter": True},
            },
        )
        self.daemon.add_message(
            "wx-pt-mg2", "wxid_alice", "", type_=IMAGE, server="9021",
            mediaGroup={"id": "grp-pt", "count": 2},
        )
        await self._wx_event("wx-pt-mg1", "wxid_alice")
        await self._wx_event("wx-pt-mg2", "wxid_alice")
        await self._drain_bg()
        self.assertEqual(self.bot.sent[-2].kwargs["reply_to"], 401)
        self.assertEqual(self.bot.sent[-2].kwargs["caption"], "<blockquote>…吃火锅…</blockquote>")

        # 5) Unmapped group compact media partial reply -> shows sender + partial excerpt (NOT full original text)
        self.daemon.add_message(
            "wx-pt-unmapped", "12345@chatroom", "", type_=IMAGE, sender="wxid_bob", server="9013",
            quote={
                "serverId": "9888", "type": 1, "state": "missing",
                "senderId": "wxid_alice", "direction": "incoming",
                "partial": {"text": "周末爬山", "truncatedBefore": False, "truncatedAfter": True},
            },
        )
        await self._wx_event("wx-pt-unmapped", "12345@chatroom")
        s_un = self.bot.sent[-1]
        self.assertIsNone(s_un.kwargs["reply_to"])
        self.assertEqual(s_un.kwargs["caption"], "<b>Bob</b>：\n<blockquote>Alice：周末爬山…</blockquote>")

    async def test_tg_partial_quotes_send_verified_partial_and_strip_on_voice(self):
        self.daemon.add_message(
            "wx-orig-p1", "wxid_alice", "第一段：你好 [呲牙] 第二段：吃火锅 第三段：吃火锅",
            type_=1, server="9101", direction="incoming",
        )
        self.b.store.map_message(-1001, "user", 201, "wxid_alice", "wx-orig-p1", "9101")

        # 1) Text partial quote with WeChat emoji alignment ([呲牙] rendered as 😁 on TG)
        rpc_calls = 0

        async def _unused_get_reply():
            nonlocal rpc_calls
            rpc_calls += 1
            return SimpleNamespace(raw_text="第一段：你好 😁 第二段：吃火锅 第三段：吃火锅")

        await self.b.on_tg_message(tg_event(
            -1001, 301, "表情对上了", reply_to=201,
            quote_text="你好 😁", quote_offset=4, get_reply_message=_unused_get_reply,
        ))
        self.assertEqual(rpc_calls, 0)  # unique match skips Telegram RPC
        self.assertEqual(
            self.daemon.sends[-1][0]["quote"],
            {"messageId": "wx-orig-p1", "serverId": "9101", "partial": {"text": "你好 [呲牙]"}},
        )

        # 2) Repeated substring disambiguated via lazy get_reply_message() + UTF-16 offset
        # Rendered: "第一段：你好 😁 第二段：吃火锅 第三段：吃火锅"
        # UTF-16 offsets: "第一段：你好 "(7) + "😁"(2) + " 第二段：吃火锅 第三段："(13) = 22
        await self.b.on_tg_message(tg_event(
            -1001, 302, "选第二个", reply_to=201,
            quote_text="吃火锅", quote_offset=22, get_reply_message=_unused_get_reply,
        ))
        self.assertEqual(rpc_calls, 1)
        self.assertEqual(
            self.daemon.sends[-1][0]["quote"],
            {"messageId": "wx-orig-p1", "serverId": "9101", "partial": {"text": "吃火锅", "occurrence": 1}},
        )

        # 3) Photo / video / sticker partial replies carry `quote.partial`
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 303, kind="photo", reply_to=201, quote_text="第一段",
        ))
        self.assertEqual(
            self.daemon.sends[-1][0]["quote"],
            {"messageId": "wx-orig-p1", "serverId": "9101", "partial": {"text": "第一段"}},
        )

        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 304, kind="sticker", reply_to=201, quote_text="第二段",
        ))
        self.assertEqual(
            self.daemon.sends[-1][0]["quote"],
            {"messageId": "wx-orig-p1", "serverId": "9101", "partial": {"text": "第二段"}},
        )

        # 4) Voice reply strips `partial` up front and sends clean whole-message quote
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 305, kind="voice", reply_to=201, quote_text="第一段",
        ))
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "voice")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-orig-p1", "serverId": "9101"})

        # 5) Album (`media_batch`) partial reply carries `quote.partial`
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 306, kind="photo", grouped_id=9501, reply_to=201, quote_text="第一段",
        ))
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 307, kind="photo", grouped_id=9501,
        ))
        await self._drain_bg()
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "media_batch")
        self.assertEqual(
            self.daemon.sends[-1][0]["quote"],
            {"messageId": "wx-orig-p1", "serverId": "9101", "partial": {"text": "第一段"}},
        )

    async def test_partial_quote_two_level_fallback_to_whole_quote_then_plain_reusing_uploads(self):
        self.daemon.add_message(
            "wx-orig-fb", "wxid_alice", "前半句，后半句", type_=1, server="9201", direction="incoming",
        )
        self.b.store.map_message(-1001, "user", 210, "wxid_alice", "wx-orig-fb", "9201")

        # 1) Text partial quote rejected by older daemon (< 4.14.0, 400 invalid_request) -> retries whole quote
        self.daemon.text_quote_error = [(400, "invalid_request")]
        await self.b.on_tg_message(tg_event(-1001, 320, "老版本兼容", reply_to=210, quote_text="前半句"))
        self.assertEqual(self.daemon.sends[-1][1], "tg--1001-320-whole")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-orig-fb", "serverId": "9201"})

        # 2) Photo partial quote rejected with quote_partial_text_not_found -> retries whole quote reusing upload
        n_up = len(self.daemon.uploads)
        self.daemon.media_quote_error = [(400, "quote_partial_text_not_found")]
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 321, kind="photo", reply_to=210, quote_text="前半句",
        ))
        self.assertEqual(len(self.daemon.uploads), n_up + 1)
        self.assertEqual(self.daemon.sends[-1][1], "tg--1001-321-whole")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-orig-fb", "serverId": "9201"})

        # 3) Photo partial quote rejected AND whole quote also rejected -> degrades to plain reusing same upload
        n_up = len(self.daemon.uploads)
        self.daemon.media_quote_error = [(400, "quote_partial_text_not_found"), (404, "quote_target_unavailable")]
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 322, kind="photo", reply_to=210, quote_text="前半句",
        ))
        self.assertEqual(len(self.daemon.uploads), n_up + 1)
        self.assertEqual(self.daemon.sends[-1][1], "tg--1001-322-plain")
        self.assertNotIn("quote", self.daemon.sends[-1][0])

        # 4) Recalled target (410 message_recalled) skips `-whole` and goes straight to `-plain`
        n_up = len(self.daemon.uploads)
        self.daemon.media_quote_error = [(410, "message_recalled")]
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 323, kind="photo", reply_to=210, quote_text="前半句",
        ))
        self.assertEqual(len(self.daemon.uploads), n_up + 1)
        self.assertEqual(self.daemon.sends[-1][1], "tg--1001-323-plain")
        self.assertNotIn("quote", self.daemon.sends[-1][0])

        # 5) Album (`media_batch`) partial quote rejected -> retries whole quote reusing all uploads
        n_up = len(self.daemon.uploads)
        self.daemon.media_quote_error = [(400, "quote_partial_text_unsupported")]
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 324, kind="photo", grouped_id=9502, reply_to=210, quote_text="后半句",
        ))
        await self.b.on_tg_message(_tg_reply_media_event(
            -1001, 325, kind="photo", grouped_id=9502,
        ))
        await self._drain_bg()
        self.assertEqual(len(self.daemon.uploads), n_up + 2)
        self.assertEqual(self.daemon.sends[-1][0]["kind"], "media_batch")
        self.assertEqual(self.daemon.sends[-1][1], "tg-batch--1001-324-2-whole")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "wx-orig-fb", "serverId": "9201"})


if __name__ == "__main__":
    unittest.main()
