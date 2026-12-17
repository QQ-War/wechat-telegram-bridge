"""Tests for Cloudflare Workers AI voice transcription button & callback flow."""
from __future__ import annotations

import asyncio
import base64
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
from bridge.stt import (
    DEFAULT_MODEL,
    DEFAULT_PROMPT,
    MAX_AUDIO_BYTES,
    CloudflareWhisperClient,
    STTError,
)
from tests.fakes import FORUM, OWNER, BridgeTestMixin, FakeDaemon, _button_texts, _CallbackEvent
from tests.test_botapi import FakeTelegramBotApiServer

FAKE_OGG = b"OggS\x00\x02fake-opus-voice-bytes"


class _FakeVoiceMessage:
    def __init__(self, msg_id: int, message: str = "", entities=None, *, audio: bytes | None = FAKE_OGG,
                 download_error: Exception | None = None):
        self.id = msg_id
        self.message = message
        self.entities = list(entities or [])
        self.voice = True
        self._audio = audio
        self._download_error = download_error
        self.downloads = 0

    async def download_media(self, file=bytes):
        self.downloads += 1
        if self._download_error is not None:
            raise self._download_error
        return self._audio


class CloudflareWhisperClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_transcribe_request_format_and_text_extraction(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={
                "success": True,
                "result": {"text": "  你好，明天见。  ", "word_count": 3},
                "errors": [],
            })

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = CloudflareWhisperClient("acc_123", "tok_secret", http_client=http)
        try:
            text = await client.transcribe(FAKE_OGG)
        finally:
            await client.close()
            await http.aclose()

        self.assertEqual(text, "你好，明天见。")
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req.method, "POST")
        self.assertEqual(
            str(req.url),
            f"https://api.cloudflare.com/client/v4/accounts/acc_123/ai/run/{DEFAULT_MODEL}",
        )
        self.assertEqual(req.headers["authorization"], "Bearer tok_secret")
        body = json.loads(req.content)
        self.assertEqual(body["audio"], base64.b64encode(FAKE_OGG).decode("ascii"))
        self.assertEqual(body["task"], "transcribe")
        self.assertIs(body["vad_filter"], True)
        self.assertEqual(body["initial_prompt"], DEFAULT_PROMPT)
        self.assertNotIn("language", body)

    async def test_transcribe_custom_model_language_empty_prompt_and_segments_fallback(self):
        seen_bodies: list[dict] = []
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            seen_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={
                "success": True,
                "result": {
                    "text": "",
                    "segments": [{"text": " 第一句，"}, {"text": "第二句。 "}],
                },
            })

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = CloudflareWhisperClient(
            "acc_456", "tok", model="@cf/openai/whisper-large-v3-turbo",
            language="zh", prompt="", http_client=http,
        )
        try:
            text = await client.transcribe(FAKE_OGG)
        finally:
            await client.close()
            await http.aclose()

        self.assertEqual(text, "第一句，第二句。")
        self.assertEqual(seen_bodies[0]["language"], "zh")
        self.assertNotIn("initial_prompt", seen_bodies[0])
        self.assertTrue(seen_urls[0].endswith("/accounts/acc_456/ai/run/@cf/openai/whisper-large-v3-turbo"))

    async def test_transcribe_error_mapping_and_validation(self):
        cases = [
            (401, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}, "auth"),
            (403, {"success": False, "errors": [{"code": 10000, "message": "Forbidden"}]}, "auth"),
            (429, {"success": False, "errors": [{"code": 3040, "message": "Daily neurons limit reached"}]}, "rate_limit"),
            (413, {"success": False, "errors": [{"message": "Payload too large"}]}, "too_large"),
            (500, {"success": False, "errors": [{"message": "Internal failure"}]}, "api_error"),
            (200, {"success": False, "errors": [{"message": "Model quota exceeded"}]}, "rate_limit"),
        ]
        for status, payload, expected_code in cases:
            with self.subTest(status=status, expected_code=expected_code):
                http = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _r, s=status, p=payload: httpx.Response(s, json=p))
                )
                client = CloudflareWhisperClient("acc", "tok", http_client=http)
                try:
                    with self.assertRaises(STTError) as ctx:
                        await client.transcribe(FAKE_OGG)
                    self.assertEqual(ctx.exception.code, expected_code)
                finally:
                    await client.close()
                    await http.aclose()

        # Invalid JSON response
        http_bad = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(502, text="<html>bad gateway</html>"))
        )
        client_bad = CloudflareWhisperClient("acc", "tok", http_client=http_bad)
        try:
            with self.assertRaises(STTError) as ctx:
                await client_bad.transcribe(FAKE_OGG)
            self.assertEqual(ctx.exception.code, "bad_response")
        finally:
            await client_bad.close()
            await http_bad.aclose()

        # Timeout
        def timeout_handler(_r: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        http_to = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
        client_to = CloudflareWhisperClient("acc", "tok", http_client=http_to)
        try:
            with self.assertRaises(STTError) as ctx:
                await client_to.transcribe(FAKE_OGG)
            self.assertEqual(ctx.exception.code, "timeout")
        finally:
            await client_to.close()
            await http_to.aclose()

        # Empty & oversized audio
        client_val = CloudflareWhisperClient("acc", "tok")
        with self.assertRaises(STTError) as ctx_empty:
            await client_val.transcribe(b"")
        self.assertEqual(ctx_empty.exception.code, "empty_audio")
        with self.assertRaises(STTError) as ctx_big:
            await client_val.transcribe(b"x" * (MAX_AUDIO_BYTES + 1))
        self.assertEqual(ctx_big.exception.code, "audio_too_large")


class VoiceSttConfigTests(unittest.TestCase):
    def test_config_defaults_env_overrides_and_validation(self):
        base_env = {"TG_BOT_TOKEN": "123:tok", "WECHAT_TOKEN": "wx-tok"}
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.toml"

            cfg_default = load_config(missing, base_env)
            self.assertFalse(cfg_default.bridge.voice_stt_enabled)
            self.assertEqual(cfg_default.bridge.voice_stt_model, DEFAULT_MODEL)
            self.assertEqual(cfg_default.bridge.voice_stt_prompt, DEFAULT_PROMPT)

            cfg_on = load_config(missing, {
                **base_env,
                "CF_ACCOUNT_ID": "acct123",
                "CF_API_TOKEN": "cf-secret",
                "VOICE_STT_MODEL": "@cf/openai/whisper-large-v3-turbo",
                "VOICE_STT_LANGUAGE": "zh",
                "VOICE_STT_PROMPT": "简体提示词",
                "VOICE_STT_PROXY": "socks5://127.0.0.1:7890",
            })
            self.assertTrue(cfg_on.bridge.voice_stt_enabled)
            self.assertEqual(cfg_on.bridge.cf_account_id, "acct123")
            self.assertEqual(cfg_on.bridge.cf_api_token, "cf-secret")
            self.assertEqual(cfg_on.bridge.voice_stt_language, "zh")
            self.assertEqual(cfg_on.bridge.voice_stt_prompt, "简体提示词")
            self.assertEqual(cfg_on.bridge.voice_stt_proxy, "socks5://127.0.0.1:7890")

            # Half-configured raises ValueError
            with self.assertRaises(ValueError):
                load_config(missing, {**base_env, "CF_ACCOUNT_ID": "acct123"})
            with self.assertRaises(ValueError):
                load_config(missing, {**base_env, "CF_API_TOKEN": "cf-secret"})

            # Invalid proxy or account_id
            with self.assertRaises(ValueError):
                BridgeConfig(voice_stt_proxy="ftp://bad.example:21")
            with self.assertRaises(ValueError):
                BridgeConfig(cf_account_id="bad/account")
            with self.assertRaises(ValueError):
                BridgeConfig(cf_account_id="bad account")

            # Empty voice_stt_model falls back to default
            self.assertEqual(BridgeConfig(voice_stt_model="   ").voice_stt_model, DEFAULT_MODEL)


class VoiceTranscribeBridgeTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.cf_calls: list[dict] = []
        self._cf_handler = lambda req: httpx.Response(200, json={"success": True, "result": {"text": "你好，明天见。"}})
        self._cf_http: httpx.AsyncClient | None = None

    async def asyncTearDown(self):
        if self._cf_http is not None:
            await self._cf_http.aclose()
        await super().asyncTearDown()

    def _enable_stt(self, handler=None):
        if handler is not None:
            self._cf_handler = handler

        def _dispatch(request: httpx.Request) -> httpx.Response:
            self.cf_calls.append(json.loads(request.content))
            return self._cf_handler(request)

        self._cf_http = httpx.AsyncClient(transport=httpx.MockTransport(_dispatch))
        self.b.stt = CloudflareWhisperClient("acc1", "tok1", http_client=self._cf_http)

    def _seed_voice(self, mid: str, tid: str, *, kind: str = "direct", sender: str | None = None,
                    sender_name: str = "张三"):
        self.daemon.add_thread(tid, "测试群" if kind == "group" else sender_name, kind=kind)
        if kind == "group" and sender:
            self.daemon.add_contact(sender, sender_name)
        self.daemon.add_message(mid, tid, body="", type_=34, sender=sender or tid)
        aid = f"asset-{mid}"
        self.daemon.media[mid] = [{
            "id": aid, "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes[aid] = (FAKE_OGG, "audio/ogg")

    async def test_voice_button_only_attached_when_stt_enabled_including_retry(self):
        # Disabled by default: no button
        self._seed_voice("mv1", "wxid_alice")
        self.b.store.link("wxid_alice", -1001, "Alice")
        await self.event("mv1", "wxid_alice")
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertIsNone(self.b.bot.sent[0].kwargs.get("buttons"))

        # Enabled: button attached on direct, group, and voice-updated retry
        self._enable_stt()
        self._seed_voice("mv2", "wxid_alice")
        await self.event("mv2", "wxid_alice")
        voice_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(voice_sent), ["📝 转文字"])
        b0 = voice_sent.kwargs["buttons"][0][0]
        b0_data = getattr(getattr(b0, "type", None), "data", None) or getattr(b0, "data", None)
        self.assertEqual(b0_data, b"vtt:run")

        # Failed voice retry via _on_wx_voice_updated also attaches button
        self.daemon.add_message("mv3", "wxid_alice", body="", type_=34, sender="wxid_alice")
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

    async def test_direct_and_group_voice_caption_edit_in_place(self):
        self._enable_stt()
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
        self.assertEqual(len(self.cf_calls), 0)

        # Owner triggers transcription
        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-2001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)
        self.assertEqual(len(self.cf_calls), 1)
        # First edit sets busy button (text=None), second edits caption & removes button
        self.assertEqual(len(self.b.bot.edited), 2)
        self.assertIsNone(self.b.bot.edited[0][2])
        self.assertEqual(self.b.bot.edited[0][3]["buttons"][0][0].text, "⏳ 转写中…")
        self.assertEqual(self.b.bot.edited[1][2], "<blockquote>📝 你好，明天见。</blockquote>")
        self.assertEqual(self.b.bot.edited[1][3]["parse_mode"], "html")
        self.assertIsNone(self.b.bot.edited[1][3]["buttons"])

        # 2. Group chat voice with HTML special chars in bold sender name
        self._cf_handler = lambda _r: httpx.Response(200, json={"success": True, "result": {"text": "收到 <ok> & 马上来"}})
        self._seed_voice("mv_grp", "123@chatroom", kind="group", sender="wxid_ab", sender_name="A&B <1>")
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
        self.assertEqual(
            self.b.bot.edited[-1][2],
            "<b>A&amp;B &lt;1&gt;</b>：\n<blockquote>📝 收到 &lt;ok&gt; &amp; 马上来</blockquote>",
        )
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])

    async def test_overflow_over_1024_utf16_and_caption_too_long_fallback_reply(self):
        # 520 non-BMP emoji = 1040 UTF-16 code units (> 1024 even though len() == 520!)
        emoji_text = "😀" * 520
        self._enable_stt(lambda _r: httpx.Response(200, json={"success": True, "result": {"text": emoji_text}}))
        self._seed_voice("mv_long", "wxid_long")
        self.b.store.link("wxid_long", -3001, "Long")
        await self.event("mv_long", "wxid_long")
        sent = self.b.bot.sent[-1]
        before_count = len(self.b.bot.sent)

        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)

        # No caption edit with transcript; last edit clears button only (text=None, buttons=None)
        self.assertIsNone(self.b.bot.edited[-1][2])
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])
        # Reply sent to voice message
        self.assertEqual(len(self.b.bot.sent), before_count + 1)
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), sent.id)
        self.assertTrue(reply.kwargs.get("silent"))
        self.assertIn(emoji_text, reply.text)

        # Also test explicit MediaCaptionTooLongError fallback
        self._cf_handler = lambda _r: httpx.Response(200, json={"success": True, "result": {"text": "短文本但服务端拒收"}})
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

        # Very long (>4000 chars) transcript splits cleanly into multiple replies targeting the voice msg
        self.b.bot.edit_message = orig_edit
        very_long = "测" * 4500
        self._cf_handler = lambda _r: httpx.Response(200, json={"success": True, "result": {"text": very_long}})
        before_count3 = len(self.b.bot.sent)
        ev3 = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                             msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev3)
        replies = self.b.bot.sent[before_count3:]
        self.assertGreaterEqual(len(replies), 2)
        for rep in replies:
            self.assertEqual(rep.kwargs.get("reply_to"), sent.id)
        self.assertEqual("".join(r.text for r in replies).count("测"), 4500)

    async def test_empty_result_api_error_and_double_click_dedup(self):
        # 1. Empty transcript restores button
        self._enable_stt(lambda _r: httpx.Response(200, json={"success": True, "result": {"text": "   "}}))
        ev_empty = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=501,
                                  msg=_FakeVoiceMessage(501, ""))
        await self.b.on_bot_callback(ev_empty)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertEqual(ev_empty.answers[-1], ("未识别到有效语音内容", False))

        # 2. API quota error restores button & alerts user
        self._cf_handler = lambda _r: httpx.Response(
            429, json={"success": False, "errors": [{"code": 3040, "message": "quota exceeded"}]}
        )
        ev_err = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=502,
                                msg=_FakeVoiceMessage(502, ""))
        await self.b.on_bot_callback(ev_err)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertTrue(ev_err.answers[-1][1])
        self.assertIn("免费额度", ev_err.answers[-1][0])

        # 3. Clicking busy button directly
        ev_busy = _CallbackEvent(OWNER, b"vtt:busy", chat_id=-4001, msg_id=503)
        await self.b.on_bot_callback(ev_busy)
        self.assertEqual(ev_busy.answers, [("正在转写中，请稍候…", False)])

        # 4. Concurrent double-click on same voice issues only 1 Cloudflare request
        self.cf_calls.clear()
        gate = asyncio.Event()
        entered = asyncio.Event()

        class _SlowStt:
            async def transcribe(self, audio: bytes) -> str:
                self.calls += 1
                entered.set()
                await gate.wait()
                return "并发只转一次"

            async def close(self) -> None:
                pass

            calls = 0

        slow = _SlowStt()
        self.b.stt = slow
        ev_a = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=504,
                              msg=_FakeVoiceMessage(504, ""))
        ev_b = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=504,
                              msg=_FakeVoiceMessage(504, ""))
        t1 = asyncio.create_task(self.b.on_bot_callback(ev_a))
        await entered.wait()
        await self.b.on_bot_callback(ev_b)
        self.assertEqual(ev_b.answers, [("正在转写中，请稍候…", False)])
        gate.set()
        await t1
        self.assertEqual(slow.calls, 1)
        self.assertEqual(self.b.bot.edited[-1][2], "<blockquote>📝 并发只转一次</blockquote>")


class VoiceTranscribeBotApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.tg_server = FakeTelegramBotApiServer()
        self.tg_http = httpx.AsyncClient(transport=httpx.MockTransport(self.tg_server.handler))
        self.cf_text = "纯 Bot API 转写成功。"
        self.cf_http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"success": True, "result": {"text": self.cf_text}})
            )
        )
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(bot_token=self.tg_server.token),
            BridgeConfig(
                mode="topics",
                forum_chat=FORUM,
                create_interval_seconds=0,
                sync_avatar=False,
                cf_account_id="acc_botapi",
                cf_api_token="tok_botapi",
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
        self.b.stt = CloudflareWhisperClient("acc_botapi", "tok_botapi", http_client=self.cf_http)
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
        await self.cf_http.aclose()
        self.tmp.cleanup()

    async def test_botapi_send_voice_and_edit_caption_preserving_entities(self):
        self.daemon.add_thread("grp1@chatroom", "项目群", kind="group")
        self.daemon.add_contact("wxid_zs", "张三")
        self.daemon.add_message("mv_ba1", "grp1@chatroom", body="", type_=34, sender="wxid_zs")
        self.daemon.media["mv_ba1"] = [{
            "id": "asset-ba1", "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes["asset-ba1"] = (FAKE_OGG, "audio/ogg")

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
        self.tg_server.add_file("voice-fid-1", "voice/v1.ogg", FAKE_OGG)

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

        methods = [m for m, _, _ in self.tg_server.calls]
        self.assertIn("editMessageReplyMarkup", methods)
        self.assertIn("editMessageCaption", methods)
        self.assertNotIn("editMessageText", methods)
        cap_call = next(p for m, p, _ in self.tg_server.calls if m == "editMessageCaption")
        self.assertEqual(cap_call["caption"], "<b>张三</b>：\n<blockquote>📝 纯 Bot API 转写成功。</blockquote>")
        self.assertEqual(cap_call["parse_mode"], "HTML")
        self.assertEqual(cap_call["reply_markup"], {"inline_keyboard": []})

    async def test_botapi_topics_overflow_reply_after_restart_routes_to_topic(self):
        # Clear cached message threads to simulate container restart
        self.b.bot._msg_threads.clear()
        self.cf_text = "长" * 1100
        self.tg_server.add_file("voice-fid-2", "voice/v2.ogg", FAKE_OGG)
        topic_id = 10050
        voice_msg_id = 777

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
        self.assertIn(self.cf_text, send_calls[0]["text"])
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
