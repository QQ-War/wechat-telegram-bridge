"""Tests for WeChat native message translation (agent-wechat >= 4.15.0 #1441)."""
from __future__ import annotations

import asyncio
import unittest

from telethon import errors

from bridge import tghtml
from bridge.formatting import is_non_chinese_translatable
from bridge.wechat import WeChatError
from tests.fakes import OWNER, BridgeTestMixin, _button_texts, _CallbackEvent

FAKE_OGG = b"OggS\x00\x02fake-opus-voice-bytes"


class _FakeTextMessage:
    def __init__(self, msg_id: int, message: str = "", entities=None, *, voice: bool = False):
        self.id = msg_id
        self.message = message
        self.entities = list(entities or [])
        self.voice = voice
        self.media = None


class TranslationHelperTests(unittest.TestCase):
    def test_is_non_chinese_translatable_table(self):
        cases = [
            # Pure Chinese / Chinese with tech terms -> False
            ("你好，明天见", False),
            ("帮我看下这个 Docker API 报错", False),
            ("去KTV还是买iPad？", False),
            ("好的，收到！", False),
            # Empty / digits / emoji / URLs / WeChat emoji tags / pure mentions -> False
            ("", False),
            ("   ", False),
            ("123456789", False),
            ("😀👍🎉", False),
            ("https://example.com/hello/world", False),
            ("[微笑][旺柴]", False),
            ("@Alice", False),
            ("a", False),
            # Over 16 KiB -> False (WeChat rejects with translation_text_too_long)
            ("a" * 16385, False),
            # Non-Chinese languages -> True
            ("Hello, see you tomorrow!", True),
            ("Hi", True),
            ("@张三 Hello everyone!", True),
            ("こんにちは、元気ですか？", True),
            ("東京タワーに行きました", True),
            ("안녕하세요, 반갑습니다", True),
            ("Bonjour tout le monde", True),
            ("Привет, как дела?", True),
            ("مرحبا بالعالم", True),
            ("สวัสดีครับ", True),
            ("Hello everyone, welcome to 北京 for our annual conference!", True),
        ]
        for text, want in cases:
            with self.subTest(text=text[:40]):
                self.assertEqual(is_non_chinese_translatable(text), want)


class MessageTranslationBridgeTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True

    def _seed_voice(self, mid: str, tid: str, *, transcript: dict | None = None, translation: dict | None = None):
        self.daemon.add_thread(tid, "Alice", kind="direct")
        extra = {}
        if transcript is not None:
            extra["transcript"] = transcript
        if translation is not None:
            extra["translation"] = translation
        self.daemon.add_message(mid, tid, body="", type_=34, sender=tid, server=f"srv-{mid}", **extra)
        aid = f"asset-{mid}"
        self.daemon.media[mid] = [{
            "id": aid, "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes[aid] = (FAKE_OGG, "audio/ogg")

    async def test_wechat_client_translate_and_clear_endpoints(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_message("m_en", "wxid_alice", body="Good morning!", type_=1)
        self.daemon.translation_results[("m_en", "zh_CN")] = {
            "provider": "wechat", "text": "早上好！", "to": "zh_CN",
        }

        res = await self.b.wx.translate_message("m_en", "zh_CN")
        self.assertEqual(res, {"provider": "wechat", "text": "早上好！", "to": "zh_CN"})
        self.assertEqual(self.daemon.translation_calls, [("m_en", "zh_CN")])

        cleared = await self.b.wx.clear_message_translation("m_en")
        self.assertEqual(cleared, {"messageId": "m_en"})
        self.assertEqual(self.daemon.translation_clear_calls, ["m_en"])

        # Invalid language rejected by daemon
        with self.assertRaises(WeChatError) as ctx:
            await self.b.wx.translate_message("m_en", "xx")
        self.assertEqual(ctx.exception.code, "invalid_translation_language")

        # Voice without transcript rejected with voice_transcript_required
        self._seed_voice("mv_notr", "wxid_alice")
        with self.assertRaises(WeChatError) as ctx2:
            await self.b.wx.translate_message("mv_notr", "zh_CN")
        self.assertEqual(ctx2.exception.code, "voice_transcript_required")

    async def test_non_chinese_text_and_quote_attach_button_while_chinese_does_not(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -1001, "Alice")

        # 1. Chinese text -> no translate button
        self.daemon.add_message("m_zh", "wxid_alice", body="明天上午十点开会", type_=1, server="srv-zh")
        await self.event("m_zh", "wxid_alice")
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        # 2. English text -> gets 🌐 翻译 button with tr:run
        self.daemon.add_message("m_en", "wxid_alice", body="Meeting at 10am tomorrow", type_=1, server="srv-en")
        await self.event("m_en", "wxid_alice")
        sent_en = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(sent_en), ["🌐 翻译"])
        b0 = sent_en.kwargs["buttons"][0][0]
        b0_data = getattr(getattr(b0, "type", None), "data", None) or getattr(b0, "data", None)
        self.assertEqual(b0_data, b"tr:run")

        # 3. Group chat with Chinese sender name + English body -> STILL gets translate button
        self.daemon.add_thread("123@chatroom", "项目群", kind="group")
        self.daemon.add_contact("wxid_zhang", "张三")
        self.b.store.link("123@chatroom", -1002, "项目群")
        self.daemon.add_message(
            "m_grp_en", "123@chatroom", body="Please review this PR when you have time.",
            type_=1, sender="wxid_zhang", server="srv-grp-en",
        )
        await self.event("m_grp_en", "123@chatroom")
        self.assertEqual(_button_texts(self.b.bot.sent[-1]), ["🌐 翻译"])

        # 4. Quoted text reply (49/57): Chinese quote + Japanese reply body -> gets translate button
        self.daemon.add_message(
            "m_quote_ja", "wxid_alice", body="ありがとうございます！",
            type_=49, appMessageType=57, server="srv-qja",
            quote={"senderName": "我", "content": "发给你了"},
        )
        await self.event("m_quote_ja", "wxid_alice")
        self.assertEqual(_button_texts(self.b.bot.sent[-1]), ["🌐 翻译"])

        # 5. Quoted text reply with Chinese reply body -> no translate button
        self.daemon.add_message(
            "m_quote_zh", "wxid_alice", body="好的收到",
            type_=49, appMessageType=57, server="srv-qzh",
            quote={"senderName": "Alice", "content": "Please confirm"},
        )
        await self.event("m_quote_zh", "wxid_alice")
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        # 6. Pre-saved translation on incoming text renders directly in blockquote and omits button
        self.daemon.add_message(
            "m_saved_tr", "wxid_alice", body="See you soon <3", type_=1, server="srv-saved",
            translation={"provider": "wechat", "text": "回头见 <3", "to": "zh_CN"},
        )
        await self.event("m_saved_tr", "wxid_alice")
        saved_sent = self.b.bot.sent[-1]
        self.assertIsNone(saved_sent.kwargs.get("buttons"))
        self.assertIn("<blockquote>🌐 回头见 &lt;3</blockquote>", saved_sent.text)

    async def test_translate_button_callback_in_place_edit_overflow_and_errors(self):
        self.daemon.add_thread("123@chatroom", "项目群", kind="group")
        self.daemon.add_contact("wxid_ab", "A&B <1>")
        self.daemon.group_members["123@chatroom"] = [{"id": "wxid_ab", "displayName": "A&B <1>"}]
        self.b.store.link("123@chatroom", -2001, "项目群")
        self.daemon.add_message(
            "m_cb", "123@chatroom", body="Hello <team> & welcome!",
            type_=1, sender="wxid_ab", server="srv-cb",
        )
        self.daemon.translation_results[("m_cb", "zh_CN")] = {
            "provider": "wechat", "text": "你好 <团队> & 欢迎！", "to": "zh_CN",
        }
        await self.event("m_cb", "123@chatroom")
        sent = self.b.bot.sent[-1]

        # Non-owner blocked
        bad_ev = _CallbackEvent(999999, b"tr:run", chat_id=-2001, msg_id=sent.id,
                                msg=_FakeTextMessage(sent.id, sent.text))
        await self.b.on_bot_callback(bad_ev)
        self.assertEqual(bad_ev.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(self.daemon.translation_calls, [])

        # Owner clicks 🌐 翻译 -> busy button -> edited in-place with blockquote & buttons=None
        plain_orig, ents_orig = tghtml.HTML.parse(sent.text)
        self.b.bot.edited.clear()
        ev = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent.id,
                            msg=_FakeTextMessage(sent.id, plain_orig, ents_orig))
        await self.b.on_bot_callback(ev)
        self.assertEqual(self.daemon.translation_calls, [("m_cb", "zh_CN")])
        self.assertEqual(len(self.b.bot.edited), 2)
        self.assertEqual(self.b.bot.edited[0][3]["buttons"][0][0].text, "⏳ 翻译中…")
        self.assertEqual(
            self.b.bot.edited[1][2],
            "<b>A&amp;B &lt;1&gt;</b>：\nHello &lt;team&gt; &amp; welcome!\n"
            "<blockquote>🌐 你好 &lt;团队&gt; &amp; 欢迎！</blockquote>",
        )
        self.assertIsNone(self.b.bot.edited[1][3]["buttons"])

        # Clicking busy button directly
        ev_busy = _CallbackEvent(OWNER, b"tr:busy", chat_id=-2001, msg_id=sent.id)
        await self.b.on_bot_callback(ev_busy)
        self.assertEqual(ev_busy.answers, [("正在翻译中，请稍候…", False)])

        # Explicit MessageTooLongError on edit -> falls back to silent reply
        orig_edit = self.b.bot.edit_message

        async def too_long_edit(chat, msg_id, text=None, **kw):
            if text is not None:
                raise errors.MessageTooLongError(request=None)
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = too_long_edit
        before_tl = len(self.b.bot.sent)
        ev_tl = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent.id,
                               msg=_FakeTextMessage(sent.id, plain_orig, ents_orig))
        await self.b.on_bot_callback(ev_tl)
        self.assertEqual(len(self.b.bot.sent), before_tl + 1)
        self.assertEqual(self.b.bot.sent[-1].kwargs.get("reply_to"), sent.id)
        self.assertIn("你好 &lt;团队&gt; &amp; 欢迎！", self.b.bot.sent[-1].text)
        self.b.bot.edit_message = orig_edit

        # Overflow > 4096 UTF-16 -> clears button & sends silent reply
        self.daemon.add_message("m_long", "123@chatroom", body="Long foreign message", type_=1, sender="wxid_ab")
        self.daemon.translation_results[("m_long", "zh_CN")] = {
            "provider": "wechat", "text": "测" * 4200, "to": "zh_CN",
        }
        await self.event("m_long", "123@chatroom")
        sent_long = self.b.bot.sent[-1]
        before = len(self.b.bot.sent)
        plain_l, ents_l = tghtml.HTML.parse(sent_long.text)
        ev_long = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent_long.id,
                                 msg=_FakeTextMessage(sent_long.id, plain_l, ents_l))
        await self.b.on_bot_callback(ev_long)
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])
        replies = self.b.bot.sent[before:]
        self.assertGreaterEqual(len(replies), 2)
        self.assertEqual(replies[0].kwargs.get("reply_to"), sent_long.id)
        self.assertTrue(replies[0].kwargs.get("silent"))
        self.assertEqual("".join(r.text for r in replies).count("测"), 4200)

        # translation_not_needed -> removes button and notifies gently
        self.daemon.add_message("m_same", "123@chatroom", body="Already Chinese?", type_=1, sender="wxid_ab")
        self.daemon.translation_results[("m_same", "zh_CN")] = (400, "translation_not_needed")
        await self.event("m_same", "123@chatroom")
        sent_same = self.b.bot.sent[-1]
        ev_same = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent_same.id,
                                 msg=_FakeTextMessage(sent_same.id, sent_same.text))
        await self.b.on_bot_callback(ev_same)
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])
        self.assertEqual(ev_same.answers[-1][1], False)

        # Old agent-wechat bare 404 -> restores button + upgrade alert
        self.daemon.translation_error = (404, None)
        ev_old = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent_same.id,
                                msg=_FakeTextMessage(sent_same.id, sent_same.text))
        await self.b.on_bot_callback(ev_old)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "🌐 翻译")
        self.assertTrue(ev_old.answers[-1][1])
        self.assertIn("v4.15.0", ev_old.answers[-1][0])
        self.daemon.translation_error = None

        # Concurrent double-click dedup
        gate = asyncio.Event()
        entered = asyncio.Event()
        calls = 0

        async def slow_translate(mid: str, to: str = "zh_CN", *, timeout: float = 30.0) -> dict:
            nonlocal calls
            calls += 1
            entered.set()
            await gate.wait()
            return {"provider": "wechat", "text": "并发只翻一次", "to": to}

        self.b.wx.translate_message = slow_translate
        ev_a = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent.id,
                              msg=_FakeTextMessage(sent.id, plain_orig, ents_orig))
        ev_b = _CallbackEvent(OWNER, b"tr:run", chat_id=-2001, msg_id=sent.id,
                              msg=_FakeTextMessage(sent.id, plain_orig, ents_orig))
        t1 = asyncio.create_task(self.b.on_bot_callback(ev_a))
        await entered.wait()
        await self.b.on_bot_callback(ev_b)
        self.assertEqual(ev_b.answers, [("正在翻译中，请稍候…", False)])
        gate.set()
        await t1
        self.assertEqual(calls, 1)

    async def test_transcribed_non_chinese_voice_offers_translate_button_and_translates_in_place(self):
        self._seed_voice("mv_en", "wxid_alice")
        self.daemon.transcript_results["mv_en"] = {
            "provider": "wechat", "status": "done", "text": "Hello, let us meet tomorrow.",
        }
        self.daemon.translation_results[("mv_en", "zh_CN")] = {
            "provider": "wechat", "text": "你好，我们明天见。", "to": "zh_CN",
        }
        self.b.store.link("wxid_alice", -3001, "Alice")
        await self.event("mv_en", "wxid_alice")
        voice_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(voice_sent), ["📝 转文字"])

        # Step 1: transcribe voice -> caption edited AND 🌐 翻译 button attached because transcript is English
        ev_vtt = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=voice_sent.id,
                                msg=_FakeTextMessage(voice_sent.id, "", voice=True))
        await self.b.on_bot_callback(ev_vtt)
        self.assertEqual(self.b.bot.edited[-1][2], "<blockquote>📝 Hello, let us meet tomorrow.</blockquote>")
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "🌐 翻译")

        # Step 2: click 🌐 翻译 on the voice message -> appends translation blockquote in voice caption
        plain_cap, ents_cap = tghtml.HTML.parse(self.b.bot.edited[-1][2])
        ev_tr = _CallbackEvent(OWNER, b"tr:run", chat_id=-3001, msg_id=voice_sent.id,
                               msg=_FakeTextMessage(voice_sent.id, plain_cap, ents_cap, voice=True))
        await self.b.on_bot_callback(ev_tr)
        self.assertEqual(self.daemon.translation_calls[-1], ("mv_en", "zh_CN"))
        self.assertEqual(
            self.b.bot.edited[-1][2],
            "<blockquote>📝 Hello, let us meet tomorrow.</blockquote>\n"
            "<blockquote>🌐 你好，我们明天见。</blockquote>",
        )
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])

        # Pre-saved English transcript without translation -> attaches 🌐 翻译 button directly
        self._seed_voice(
            "mv_pre_en", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": "Good evening!"},
        )
        await self.event("mv_pre_en", "wxid_alice")
        pre_en = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(pre_en), ["🌐 翻译"])
        self.assertEqual(pre_en.kwargs.get("caption"), "<blockquote>📝 Good evening!</blockquote>")

        # Pre-saved English transcript WITH pre-saved translation -> renders both & omits button
        self._seed_voice(
            "mv_pre_both", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": "Good evening!"},
            translation={"provider": "wechat", "text": "晚上好！", "to": "zh_CN"},
        )
        await self.event("mv_pre_both", "wxid_alice")
        pre_both = self.b.bot.sent[-1]
        self.assertIsNone(pre_both.kwargs.get("buttons"))
        self.assertEqual(
            pre_both.kwargs.get("caption"),
            "<blockquote>📝 Good evening!</blockquote>\n<blockquote>🌐 晚上好！</blockquote>",
        )


if __name__ == "__main__":
    unittest.main()
