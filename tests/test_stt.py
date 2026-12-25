"""Tests for WeChat native voice transcription (agent-wechat >= 4.15.0) button & callback flow."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from telethon import errors

from bridge import tghtml
from bridge.botapi import BotApiClient
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from bridge.wechat import WeChatError
from tests.fakes import FORUM, OWNER, BridgeTestMixin, FakeDaemon, _button_texts, _CallbackEvent
from tests.test_botapi import FakeTelegramBotApiServer

FAKE_OGG = b"OggS\x00\x02fake-opus-voice-bytes"


class _FakeVoiceMessage:
    def __init__(self, msg_id: int, message: str = "", entities=None):
        self.id = msg_id
        self.message = message
        self.entities = list(entities or [])
        self.voice = True


class VoiceSttConfigCleanupTests(unittest.TestCase):
    def test_removed_cf_stt_env_and_toml_keys_ignored_cleanly(self):
        base_env = {"TG_BOT_TOKEN": "123:tok", "WECHAT_TOKEN": "wx-tok"}
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '[bridge]\n'
                'cf_account_id = "legacy_acc"\n'
                'cf_api_token = "legacy_tok"\n'
                'voice_stt_model = "@cf/openai/whisper-large-v3-turbo"\n'
                'voice_stt_language = "zh"\n'
                'voice_stt_prompt = "old prompt"\n'
                'voice_stt_proxy = "socks5://127.0.0.1:7890"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, {
                **base_env,
                "CF_ACCOUNT_ID": "env_acc",
                "CF_API_TOKEN": "env_tok",
                "VOICE_STT_MODEL": "ignored",
            })
            self.assertFalse(hasattr(cfg.bridge, "cf_account_id"))
            self.assertFalse(hasattr(cfg.bridge, "cf_api_token"))
            self.assertFalse(hasattr(cfg.bridge, "voice_stt_enabled"))
            self.assertFalse(hasattr(cfg.bridge, "voice_stt_model"))

            # Unknown non-deprecated keys still raise ValueError
            bad_path = Path(tmp) / "bad.toml"
            bad_path.write_text('[bridge]\nnot_a_real_key = true\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad_path, base_env)


class VoiceTranscribeBridgeTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True

    def _seed_voice(self, mid: str, tid: str, *, kind: str = "direct", sender: str | None = None,
                    sender_name: str = "张三", transcript: dict | None = None):
        self.daemon.add_thread(tid, "测试群" if kind == "group" else sender_name, kind=kind)
        if kind == "group" and sender:
            self.daemon.add_contact(sender, sender_name)
        extra = {}
        if transcript is not None:
            extra["transcript"] = transcript
        self.daemon.add_message(mid, tid, body="", type_=34, sender=sender or tid, server=f"srv-{mid}", **extra)
        aid = f"asset-{mid}"
        self.daemon.media[mid] = [{
            "id": aid, "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes[aid] = (FAKE_OGG, "audio/ogg")

    async def test_wechat_client_transcribe_voice_endpoint_and_errors(self):
        self._seed_voice("mv_api", "wxid_alice")
        self.daemon.transcript_results["mv_api"] = {
            "provider": "wechat", "status": "done", "text": "微信原生转写",
        }
        res = await self.b.wx.transcribe_voice("mv_api")
        self.assertEqual(res, {"provider": "wechat", "status": "done", "text": "微信原生转写"})
        self.assertEqual(self.daemon.transcript_calls, ["mv_api"])

        # Non-voice message returns voice_message_required
        self.daemon.add_message("txt1", "wxid_alice", body="hello", type_=1)
        with self.assertRaises(WeChatError) as ctx:
            await self.b.wx.transcribe_voice("txt1")
        self.assertEqual(ctx.exception.code, "voice_message_required")

    async def test_voice_button_attached_by_default_including_retry_and_presaved_transcript(self):
        # 1. Default voice message always gets the native transcribe button (zero config)
        self._seed_voice("mv1", "wxid_alice")
        self.b.store.link("wxid_alice", -1001, "Alice")
        await self.event("mv1", "wxid_alice")
        voice_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(voice_sent), ["📝 转文字"])
        b0 = voice_sent.kwargs["buttons"][0][0]
        b0_data = getattr(getattr(b0, "type", None), "data", None) or getattr(b0, "data", None)
        self.assertEqual(b0_data, b"vtt:run")

        # 2. Failed voice retry via _on_wx_voice_updated also attaches button
        self.daemon.add_message("mv3", "wxid_alice", body="", type_=34, sender="wxid_alice", server="srv-mv3")
        self.daemon.media["mv3"] = [{
            "id": "asset-mv3", "state": "failed", "variant": "normal", "kind": "voice",
            "contentType": "audio/ogg", "byteLength": 0, "filename": "voice.ogg",
            "lastFailureReason": "cdn_failed",
        }]
        self.daemon.transfer_fail_reasons["normal"] = "cdn_failed"
        await self.event("mv3", "wxid_alice")
        self.assertIn("mv3", self.b._failed_voice_msgs)
        self.daemon.transfer_fail_reasons.pop("normal", None)
        self.daemon.media["mv3"] = [{
            "id": "asset-mv3", "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes["asset-mv3"] = (FAKE_OGG, "audio/ogg")
        await self.b.handle_event({"cursor": "2", "kind": "message.updated",
                                   "data": {"messageId": "mv3", "threadId": "wxid_alice"}})
        retry_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(retry_sent), ["📝 转文字"])

        # 3. Pre-saved done transcript renders directly in caption and omits button
        self._seed_voice(
            "mv_saved", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": "官方端已转写 <ok>"},
        )
        await self.event("mv_saved", "wxid_alice")
        saved_sent = self.b.bot.sent[-1]
        self.assertIsNone(saved_sent.kwargs.get("buttons"))
        self.assertEqual(saved_sent.kwargs.get("caption"), "<blockquote>📝 官方端已转写 &lt;ok&gt;</blockquote>")

        # 4. Pre-saved failed transcript (empty text) still attaches button so user can retry
        self._seed_voice(
            "mv_failed_saved", "wxid_alice",
            transcript={"provider": "wechat", "status": "failed", "text": ""},
        )
        await self.event("mv_failed_saved", "wxid_alice")
        failed_saved_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(failed_saved_sent), ["📝 转文字"])

        # 5. Pre-saved done transcript exceeding 1024 UTF-16 code units sends voice without button + reply
        long_saved = "😀" * 520
        self._seed_voice(
            "mv_saved_long", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": long_saved},
        )
        before = len(self.b.bot.sent)
        await self.event("mv_saved_long", "wxid_alice")
        new_msgs = self.b.bot.sent[before:]
        self.assertEqual(len(new_msgs), 2)
        self.assertIsNone(new_msgs[0].kwargs.get("buttons"))
        self.assertIsNone(new_msgs[0].kwargs.get("caption"))
        self.assertEqual(new_msgs[1].kwargs.get("reply_to"), new_msgs[0].id)
        self.assertIn(long_saved, new_msgs[1].text)

    async def test_direct_and_group_voice_caption_edit_in_place(self):
        # 1. Direct chat voice (empty caption)
        self._seed_voice("mv_dir", "wxid_bob")
        self.b.store.link("wxid_bob", -2001, "Bob")
        await self.event("mv_dir", "wxid_bob")
        sent = self.b.bot.sent[-1]

        # Non-owner blocked
        bad_ev = _CallbackEvent(999999, b"vtt:run", chat_id=-2001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(bad_ev)
        self.assertEqual(bad_ev.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(self.daemon.transcript_calls, [])

        # Owner triggers native WeChat transcription
        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-2001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)
        self.assertEqual(self.daemon.transcript_calls, ["mv_dir"])
        self.assertEqual(len(self.b.bot.edited), 2)
        self.assertIsNone(self.b.bot.edited[0][2])
        self.assertEqual(self.b.bot.edited[0][3]["buttons"][0][0].text, "⏳ 转写中…")
        self.assertEqual(self.b.bot.edited[1][2], "<blockquote>📝 你好，明天见。</blockquote>")
        self.assertEqual(self.b.bot.edited[1][3]["parse_mode"], "html")
        self.assertIsNone(self.b.bot.edited[1][3]["buttons"])

        # 2. Group chat voice with HTML special chars in bold sender name
        self._seed_voice("mv_grp", "123@chatroom", kind="group", sender="wxid_ab", sender_name="A&B <1>")
        self.daemon.transcript_results["mv_grp"] = {
            "provider": "wechat", "status": "done", "text": "收到 <ok> & 马上来",
        }
        self.b.store.link("123@chatroom", -2002, "测试群")
        await self.event("mv_grp", "123@chatroom")
        grp_sent = self.b.bot.sent[-1]
        self.b.bot.edited.clear()

        plain_hdr, ents_hdr = tghtml.HTML.parse("<b>A&amp;B &lt;1&gt;</b>：")
        ev_grp = _CallbackEvent(
            OWNER, b"vtt:run", chat_id=-2002, msg_id=grp_sent.id,
            msg=_FakeVoiceMessage(grp_sent.id, plain_hdr, ents_hdr),
        )
        await self.b.on_bot_callback(ev_grp)
        self.assertEqual(self.daemon.transcript_calls[-1], "mv_grp")
        self.assertEqual(
            self.b.bot.edited[-1][2],
            "<b>A&amp;B &lt;1&gt;</b>：\n<blockquote>📝 收到 &lt;ok&gt; &amp; 马上来</blockquote>",
        )
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])

    async def test_overflow_over_1024_utf16_and_caption_too_long_fallback_reply(self):
        # 520 non-BMP emoji = 1040 UTF-16 code units (> 1024 even though len() == 520!)
        emoji_text = "😀" * 520
        self._seed_voice("mv_long", "wxid_long")
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": emoji_text,
        }
        self.b.store.link("wxid_long", -3001, "Long")
        await self.event("mv_long", "wxid_long")
        sent = self.b.bot.sent[-1]
        before_count = len(self.b.bot.sent)

        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)

        self.assertIsNone(self.b.bot.edited[-1][2])
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])
        self.assertEqual(len(self.b.bot.sent), before_count + 1)
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), sent.id)
        self.assertTrue(reply.kwargs.get("silent"))
        self.assertIn(emoji_text, reply.text)

        # Explicit MediaCaptionTooLongError fallback
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": "短文本但服务端拒收",
        }
        orig_edit = self.b.bot.edit_message

        async def flaky_edit(chat, msg_id, text=None, **kw):
            if text is not None:
                raise errors.MediaCaptionTooLongError(request=None)
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = flaky_edit
        before_count2 = len(self.b.bot.sent)
        ev2 = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                             msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev2)
        self.assertEqual(len(self.b.bot.sent), before_count2 + 1)
        self.assertEqual(self.b.bot.sent[-1].kwargs.get("reply_to"), sent.id)
        self.assertIn("短文本但服务端拒收", self.b.bot.sent[-1].text)

        # Very long (>4000 chars) transcript splits into multiple replies targeting the voice msg
        self.b.bot.edit_message = orig_edit
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": "测" * 4500,
        }
        before_count3 = len(self.b.bot.sent)
        ev3 = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                             msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev3)
        replies = self.b.bot.sent[before_count3:]
        self.assertGreaterEqual(len(replies), 2)
        for rep in replies:
            self.assertEqual(rep.kwargs.get("reply_to"), sent.id)
        self.assertEqual("".join(r.text for r in replies).count("测"), 4500)

    async def test_failed_status_api_errors_old_daemon_unmapped_and_double_click_dedup(self):
        self._seed_voice("mv_err", "wxid_err")
        self.b.store.link("wxid_err", -4001, "Err")
        await self.event("mv_err", "wxid_err")
        sent = self.b.bot.sent[-1]

        # 1. WeChat reports status=failed (no speech heard) -> restores button & notifies user
        self.daemon.transcript_results["mv_err"] = {"provider": "wechat", "status": "failed", "text": ""}
        ev_empty = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                  msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_empty)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertEqual(ev_empty.answers[-1], ("未识别到有效语音内容", False))

        # 2. WeChatError (voice_transcription_timeout) -> restores button & localized alert
        self.daemon.transcript_error = (504, "voice_transcription_timeout")
        ev_err = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_err)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertTrue(ev_err.answers[-1][1])
        self.assertIn("超时", ev_err.answers[-1][0])

        # 3. Older agent-wechat (< 4.15.0) returns bare 404 -> friendly upgrade hint
        self.daemon.transcript_error = (404, None)
        ev_old = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_old)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertTrue(ev_old.answers[-1][1])
        self.assertIn("v4.15.0", ev_old.answers[-1][0])

        # 4. Unmapped Telegram message -> alerts without hitting daemon
        self.daemon.transcript_error = None
        calls_before = len(self.daemon.transcript_calls)
        ev_unmapped = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=99999,
                                     msg=_FakeVoiceMessage(99999, ""))
        await self.b.on_bot_callback(ev_unmapped)
        self.assertEqual(len(self.daemon.transcript_calls), calls_before)
        self.assertTrue(ev_unmapped.answers[-1][1])
        self.assertIn("找不到该语音对应的微信消息", ev_unmapped.answers[-1][0])

        # 5. Clicking busy button directly
        ev_busy = _CallbackEvent(OWNER, b"vtt:busy", chat_id=-4001, msg_id=sent.id)
        await self.b.on_bot_callback(ev_busy)
        self.assertEqual(ev_busy.answers, [("正在转写中，请稍候…", False)])

        # 6. Concurrent double-click on same voice issues only 1 daemon request
        gate = asyncio.Event()
        entered = asyncio.Event()
        slow_calls = 0

        async def slow_transcribe(mid: str, *, timeout: float = 90.0) -> dict:
            nonlocal slow_calls
            slow_calls += 1
            entered.set()
            await gate.wait()
            return {"provider": "wechat", "status": "done", "text": "并发只转一次"}

        self.b.wx.transcribe_voice = slow_transcribe
        ev_a = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                              msg=_FakeVoiceMessage(sent.id, ""))
        ev_b = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                              msg=_FakeVoiceMessage(sent.id, ""))
        t1 = asyncio.create_task(self.b.on_bot_callback(ev_a))
        await entered.wait()
        await self.b.on_bot_callback(ev_b)
        self.assertEqual(ev_b.answers, [("正在转写中，请稍候…", False)])
        gate.set()
        await t1
        self.assertEqual(slow_calls, 1)
        self.assertEqual(self.b.bot.edited[-1][2], "<blockquote>📝 并发只转一次</blockquote>")


class VoiceTranscribeBotApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.tg_server = FakeTelegramBotApiServer()
        self.tg_http = httpx.AsyncClient(transport=httpx.MockTransport(self.tg_server.handler))
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(bot_token=self.tg_server.token),
            BridgeConfig(
                mode="topics",
                forum_chat=FORUM,
                create_interval_seconds=0,
                sync_avatar=False,
            ),
            Path(self.tmp.name) / "config.toml",
        )
        bot = BotApiClient(self.tg_server.token, state_dir=Path(self.tmp.name), http_client=self.tg_http)
        self.b = Bridge(cfg, bot_client=bot)
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        await self.b.bot.start(bot_token=self.tg_server.token)
        self.b.bot_me = await self.b.bot.get_me()
        self.b.bot.add_event_handler(self.b.on_bot_callback, __import__("telethon").events.CallbackQuery())
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        await self.b.bot.disconnect()
        await self.tg_http.aclose()
        self.tmp.cleanup()

    async def test_botapi_send_voice_and_edit_caption_preserving_entities(self):
        self.daemon.add_thread("grp1@chatroom", "项目群", kind="group")
        self.daemon.add_contact("wxid_zs", "张三")
        self.daemon.add_message("mv_ba1", "grp1@chatroom", body="", type_=34, sender="wxid_zs", server="srv-ba1")
        self.daemon.media["mv_ba1"] = [{
            "id": "asset-ba1", "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes["asset-ba1"] = (FAKE_OGG, "audio/ogg")
        self.daemon.transcript_results["mv_ba1"] = {
            "provider": "wechat", "status": "done", "text": "纯 Bot API 原生转写成功。",
        }

        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": "mv_ba1", "threadId": "grp1@chatroom", "origin": "live"}})

        voice_calls = [(m, p) for m, p, _ in self.tg_server.calls if m == "sendVoice"]
        self.assertEqual(len(voice_calls), 1)
        self.assertEqual(
            voice_calls[0][1]["reply_markup"],
            {"inline_keyboard": [[{"text": "📝 转文字", "callback_data": "vtt:run"}]]},
        )
        voice_msg_id = self.tg_server.next_msg_id
        topic_id = voice_calls[0][1]["message_thread_id"]

        self.tg_server.calls.clear()
        await self.b.bot.process_update({
            "update_id": 100,
            "callback_query": {
                "id": "cbq-1",
                "from": {"id": OWNER},
                "data": "vtt:run",
                "message": {
                    "message_id": voice_msg_id,
                    "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                    "is_topic_message": True,
                    "message_thread_id": topic_id,
                    "caption": "张三：",
                    "caption_entities": [{"type": "bold", "offset": 0, "length": 2}],
                    "voice": {"file_id": "voice-fid-1", "file_unique_id": "u1", "mime_type": "audio/ogg"},
                },
            },
        })
        await asyncio.gather(*list(self.b.bot._handler_tasks))

        self.assertEqual(self.daemon.transcript_calls, ["mv_ba1"])
        methods = [m for m, _, _ in self.tg_server.calls]
        self.assertIn("editMessageReplyMarkup", methods)
        self.assertIn("editMessageCaption", methods)
        self.assertNotIn("editMessageText", methods)
        cap_call = next(p for m, p, _ in self.tg_server.calls if m == "editMessageCaption")
        self.assertEqual(cap_call["caption"], "<b>张三</b>：\n<blockquote>📝 纯 Bot API 原生转写成功。</blockquote>")
        self.assertEqual(cap_call["parse_mode"], "HTML")
        self.assertEqual(cap_call["reply_markup"], {"inline_keyboard": []})

    async def test_botapi_topics_overflow_reply_after_restart_routes_to_topic(self):
        self.b.bot._msg_threads.clear()
        topic_id = 10050
        voice_msg_id = 777
        self.daemon.add_thread("grp1@chatroom", "项目群", kind="group")
        self.daemon.add_message("mv_ba2", "grp1@chatroom", body="", type_=34, sender="wxid_zs", server="srv-ba2")
        self.daemon.transcript_results["mv_ba2"] = {
            "provider": "wechat", "status": "done", "text": "长" * 1100,
        }
        self.b.store.map_message(FORUM, "bot", voice_msg_id, "grp1@chatroom", "mv_ba2", "srv-ba2")

        self.tg_server.calls.clear()
        await self.b.bot.process_update({
            "update_id": 101,
            "callback_query": {
                "id": "cbq-2",
                "from": {"id": OWNER},
                "data": "vtt:run",
                "message": {
                    "message_id": voice_msg_id,
                    "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                    "is_topic_message": True,
                    "message_thread_id": topic_id,
                    "voice": {"file_id": "voice-fid-2", "file_unique_id": "u2", "mime_type": "audio/ogg"},
                },
            },
        })
        await asyncio.gather(*list(self.b.bot._handler_tasks))

        send_calls = [p for m, p, _ in self.tg_server.calls if m == "sendMessage"]
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0]["message_thread_id"], topic_id)
        self.assertEqual(send_calls[0]["reply_parameters"]["message_id"], voice_msg_id)
        self.assertIn("长" * 1100, send_calls[0]["text"])
        markup_calls = [p for m, p, _ in self.tg_server.calls if m == "editMessageReplyMarkup"]
        self.assertEqual(markup_calls[-1]["reply_markup"], {"inline_keyboard": []})

    async def test_botapi_edit_message_falls_back_to_edit_caption(self):
        orig_handler = self.tg_server.handler

        def _reject_text_edit(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/editMessageText"):
                self.tg_server.calls.append(("editMessageText", json.loads(request.content), []))
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400,
                    "description": "Bad Request: there is no text in the message to edit",
                })
            return orig_handler(request)

        self.tg_http._transport = httpx.MockTransport(_reject_text_edit)
        self.tg_server.calls.clear()
        res = await self.b.bot.edit_message(FORUM, 888, "<blockquote>📝 hi</blockquote>", parse_mode="html", buttons=None)
        self.assertEqual(res.id, 888)
        methods = [m for m, _, _ in self.tg_server.calls]
        self.assertEqual(methods, ["editMessageText", "editMessageCaption"])


if __name__ == "__main__":
    unittest.main()
