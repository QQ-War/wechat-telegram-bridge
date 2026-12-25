"""Tests for running with TG_BOT_TOKEN alone over the Telegram HTTP Bot API (no TG_API_ID / TG_API_HASH)."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs

import httpx
from telethon import events

from bridge.botapi import BotApiClient, _make_http_client
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from tests.fakes import FORUM, OWNER, FakeDaemon, _png, _webp


class FakeTelegramBotApiServer:
    """Mock https://api.telegram.org server implementing Bot API JSON, multipart, and file downloads."""

    def __init__(self, token: str = "123456:BOT-TOK"):
        self.token = token
        self.calls: list[tuple[str, dict, list[str]]] = []  # (method, params_dict, uploaded_field_names)
        self.uploaded_files: list[tuple[str, str, bytes]] = []  # (method, field, raw_bytes)
        self.next_msg_id = 500
        self.next_topic_id = 10_000
        self.topics: dict[tuple[int, int], tuple[str, int | None]] = {}
        self.deleted_topics: set[tuple[int, int]] = set()
        self.chat_titles: dict[int, str] = {}
        self.chat_invite_links: dict[int, str] = {}
        self.export_invite_errors: set[int] = set()
        self.is_admin = True
        self.can_read_all_group_messages = False
        self.chat_is_forum: dict[int, bool] = {FORUM: True}
        self.files: dict[str, tuple[str, bytes]] = {}  # file_id -> (file_path, content)
        self.too_big_file_ids: set[str] = set()
        self.updates_batches: list[list[dict] | tuple[int, str]] = []
        self.webhook_clears = 0

    def add_file(self, file_id: str, file_path: str, data: bytes) -> None:
        self.files[file_id] = (file_path, data)

    @staticmethod
    def _parse_multipart(request: httpx.Request) -> tuple[dict[str, str], dict[str, bytes]]:
        ctype = request.headers.get("content-type", "")
        boundary = ""
        for part in ctype.split(";"):
            part = part.strip()
            if part.startswith("boundary="):
                boundary = part.split("=", 1)[1].strip('"')
                break
        assert boundary, f"missing multipart boundary in {ctype!r}"
        raw = request.content
        delim = f"--{boundary}".encode()
        fields: dict[str, str] = {}
        files: dict[str, bytes] = {}
        for chunk in raw.split(delim)[1:]:
            if chunk.startswith(b"--") or not chunk.strip():
                continue
            chunk = chunk.lstrip(b"\r\n")
            if chunk.endswith(b"\r\n"):
                chunk = chunk[:-2]
            head, sep, body = chunk.partition(b"\r\n\r\n")
            if not sep:
                continue
            head_str = head.decode("utf-8", errors="replace")
            name = ""
            is_file = "filename=" in head_str
            for seg in head_str.split(";"):
                seg = seg.strip()
                if seg.startswith("name="):
                    name = seg.split("=", 1)[1].strip('"')
                    break
            if not name:
                continue
            if is_file:
                files[name] = body
            else:
                fields[name] = body.decode("utf-8", errors="replace")
        return fields, files

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        file_prefix = f"/file/bot{self.token}/"
        if path.startswith(file_prefix):
            rel = path[len(file_prefix):]
            for _, (fpath, content) in self.files.items():
                if fpath == rel:
                    return httpx.Response(200, content=content)
            return httpx.Response(404, text="not found")

        api_prefix = f"/bot{self.token}/"
        assert path.startswith(api_prefix), f"unexpected path {path}"
        method = path[len(api_prefix):]
        ctype = request.headers.get("content-type", "")
        uploaded_names: list[str] = []
        if "multipart/form-data" in ctype:
            str_fields, bin_files = self._parse_multipart(request)
            params: dict = {}
            for k, v in str_fields.items():
                if v in ("true", "false"):
                    params[k] = v == "true"
                elif v.startswith(("{", "[")):
                    params[k] = json.loads(v)
                elif v.lstrip("-").isdigit():
                    params[k] = int(v)
                else:
                    params[k] = v
            for k, b in bin_files.items():
                uploaded_names.append(k)
                self.uploaded_files.append((method, k, b))
        elif request.content:
            if "application/json" in ctype:
                params = json.loads(request.content)
            else:
                params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        else:
            params = {}

        self.calls.append((method, params, uploaded_names))

        if method == "getMe":
            return httpx.Response(200, json={
                "ok": True,
                "result": {
                    "id": 999001,
                    "is_bot": True,
                    "first_name": "BridgeBot",
                    "username": "mybot",
                    "can_read_all_group_messages": self.can_read_all_group_messages,
                },
            })
        if method == "deleteWebhook":
            self.webhook_clears += 1
            return httpx.Response(200, json={"ok": True, "result": True})
        if method in ("setMyCommands", "setMyDefaultAdministratorRights"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "answerCallbackQuery":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getChat":
            cid = int(params["chat_id"])
            res = {
                "id": cid,
                "title": self.chat_titles.get(cid, "Group"),
                "type": "supergroup" if cid < -1000000000000 else "group",
                "is_forum": self.chat_is_forum.get(cid, False),
            }
            if link := self.chat_invite_links.get(cid):
                res["invite_link"] = link
            return httpx.Response(200, json={"ok": True, "result": res})
        if method == "exportChatInviteLink":
            cid = int(params["chat_id"])
            if cid in self.export_invite_errors:
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400, "description": "Bad Request: not enough rights to manage chat invite link",
                })
            link = f"https://t.me/+botapi_{abs(cid)}"
            self.chat_invite_links[cid] = link
            return httpx.Response(200, json={"ok": True, "result": link})
        if method == "getChatMember":
            return httpx.Response(200, json={
                "ok": True,
                "result": {"status": "administrator" if self.is_admin else "member"},
            })
        if method == "createForumTopic":
            cid = int(params["chat_id"])
            self.next_topic_id += 10
            tid = self.next_topic_id
            self.topics[(cid, tid)] = (params["name"], params.get("icon_color"))
            return httpx.Response(200, json={
                "ok": True,
                "result": {"message_thread_id": tid, "name": params["name"], "icon_color": params.get("icon_color")},
            })
        if method == "editForumTopic":
            cid, tid = int(params["chat_id"]), int(params["message_thread_id"])
            cur = self.topics.get((cid, tid), ("", None))
            if cur[0] == params.get("name"):
                return httpx.Response(400, json={"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_NOT_MODIFIED"})
            self.topics[(cid, tid)] = (params["name"], cur[1])
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "setChatTitle":
            cid = int(params["chat_id"])
            if self.chat_titles.get(cid) == params["title"]:
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400, "description": "Bad Request: chat title is not modified"
                })
            self.chat_titles[cid] = params["title"]
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "setChatPhoto":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method in ("deleteMessage", "deleteMessages"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "editMessageReplyMarkup":
            return httpx.Response(200, json={
                "ok": True,
                "result": {
                    "message_id": int(params["message_id"]),
                    "chat": {"id": int(params["chat_id"])},
                },
            })
        if method == "editMessageText":
            return httpx.Response(200, json={
                "ok": True,
                "result": {
                    "message_id": int(params["message_id"]),
                    "chat": {"id": int(params["chat_id"])},
                    "text": params.get("text", ""),
                },
            })
        if method == "editMessageCaption":
            return httpx.Response(200, json={
                "ok": True,
                "result": {
                    "message_id": int(params["message_id"]),
                    "chat": {"id": int(params["chat_id"])},
                    "caption": params.get("caption", ""),
                },
            })
        if method == "editMessageMedia":
            media_raw = params.get("media")
            media_obj = json.loads(media_raw) if isinstance(media_raw, str) else (media_raw or {})
            return httpx.Response(200, json={
                "ok": True,
                "result": {
                    "message_id": int(params["message_id"]),
                    "chat": {"id": int(params["chat_id"])},
                    "caption": media_obj.get("caption", ""),
                    "photo": [{"file_id": "edited_photo_id", "file_unique_id": "u_edited", "file_size": 123}],
                },
            })
        if method in (
            "sendMessage", "sendPhoto", "sendDocument", "sendVideo", "sendVoice", "sendSticker",
            "sendVenue", "sendLocation",
        ):
            cid = int(params["chat_id"])
            tid = params.get("message_thread_id")
            if tid is not None and (cid, int(tid)) in self.deleted_topics:
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400, "description": "Bad Request: message thread not found"
                })
            self.next_msg_id += 1
            res: dict = {
                "message_id": self.next_msg_id,
                "chat": {"id": cid},
            }
            if tid is not None:
                res["is_topic_message"] = True
                res["message_thread_id"] = int(tid)
            if method == "sendMessage":
                res["text"] = params.get("text", "")
            else:
                if "caption" in params:
                    res["caption"] = params["caption"]
                media_key = method.removeprefix("send").lower()
                res[media_key] = {"file_id": f"f-{self.next_msg_id}"}
            return httpx.Response(200, json={"ok": True, "result": res})
        if method == "sendMediaGroup":
            cid = int(params["chat_id"])
            tid = params.get("message_thread_id")
            if tid is not None and (cid, int(tid)) in self.deleted_topics:
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400, "description": "Bad Request: message thread not found"
                })
            media_raw = params.get("media")
            media_list = json.loads(media_raw) if isinstance(media_raw, str) else list(media_raw or [])
            rows = []
            for entry in media_list:
                self.next_msg_id += 1
                row: dict = {
                    "message_id": self.next_msg_id,
                    "chat": {"id": cid},
                    "photo": [{"file_id": f"f-{self.next_msg_id}"}],
                }
                if tid is not None:
                    row["is_topic_message"] = True
                    row["message_thread_id"] = int(tid)
                if entry.get("caption"):
                    row["caption"] = entry["caption"]
                rows.append(row)
            return httpx.Response(200, json={"ok": True, "result": rows})
        if method == "getFile":
            fid = params["file_id"]
            if fid in self.too_big_file_ids:
                return httpx.Response(400, json={
                    "ok": False, "error_code": 400, "description": "Bad Request: file is too big"
                })
            fpath, _ = self.files[fid]
            return httpx.Response(200, json={"ok": True, "result": {"file_id": fid, "file_path": fpath}})
        if method == "getUpdates":
            if not self.updates_batches:
                return httpx.Response(200, json={"ok": True, "result": []})
            nxt = self.updates_batches.pop(0)
            if isinstance(nxt, tuple):
                code, desc = nxt
                return httpx.Response(code, json={"ok": False, "error_code": code, "description": desc})
            return httpx.Response(200, json={"ok": True, "result": nxt})
        raise AssertionError(f"unexpected Bot API method {method}")


class BotApiConfigTests(unittest.TestCase):
    def test_bot_token_only_supports_both_groups_and_topics(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = {"TG_BOT_TOKEN": "123:ABC", "WECHAT_TOKEN": "wx-sec", "BRIDGE_DATA_DIR": str(Path(tmp) / "d")}
            # Default mode with TG_BOT_TOKEN alone is groups (bot-only groups mode).
            cfg = load_config(Path(tmp) / "missing.toml", base)
            self.assertFalse(cfg.telegram.has_mtproto)
            self.assertEqual(cfg.bridge.mode, "groups")
            self.assertEqual(cfg.telegram.api_url, "https://api.telegram.org")

            # Explicit groups and topics modes both work without TG_API_ID / TG_API_HASH.
            cfg_g = load_config(Path(tmp) / "missing.toml", {**base, "BRIDGE_MODE": "groups"})
            self.assertEqual(cfg_g.bridge.mode, "groups")
            cfg_t = load_config(Path(tmp) / "missing.toml", {**base, "BRIDGE_MODE": "topics"})
            self.assertEqual(cfg_t.bridge.mode, "topics")

            # Partial MTProto credentials (only one of TG_API_ID / TG_API_HASH) are rejected.
            with self.assertRaisesRegex(ValueError, "TG_API_HASH"):
                load_config(Path(tmp) / "missing.toml", {**base, "TG_API_ID": "12345"})
            with self.assertRaisesRegex(ValueError, "TG_API_ID"):
                load_config(Path(tmp) / "missing.toml", {**base, "TG_API_HASH": "hash_only"})

            # Custom self-hosted Bot API URL disables official 20/50 MB limits.
            cfg_local = load_config(Path(tmp) / "missing.toml", {**base, "TG_BOT_API_URL": "http://127.0.0.1:8081/"})
            self.assertEqual(cfg_local.telegram.api_url, "http://127.0.0.1:8081")
            bot_local = BotApiClient("123:ABC", base_url=cfg_local.telegram.api_url)
            self.assertIsNone(bot_local.max_upload_bytes)
            self.assertIsNone(bot_local.max_download_bytes)

            # Bridge(cfg) in groups mode wires BotApiClient with user=None and bot_only=True.
            b = Bridge(cfg)
            b._create_interval_seconds = 0.0
            try:
                self.assertIsNone(b.user)
                self.assertTrue(b.bot_only)
                self.assertFalse(b.topics)
                self.assertIsInstance(b.bot, BotApiClient)
                self.assertEqual(b.bot.max_upload_bytes, 50 * 1024 * 1024)
                self.assertEqual(b.bot.max_download_bytes, 20 * 1024 * 1024)
            finally:
                b.store.close()
                asyncio.run(b.wx.close())


class BotApiBridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.tg_server = FakeTelegramBotApiServer()
        self.tg_http = httpx.AsyncClient(transport=httpx.MockTransport(self.tg_server.handler))
        await self._build_bridge(forum_chat=0)

    async def _build_bridge(self, *, mode: str = "topics", forum_chat: int = FORUM,
                            api_url: str = "https://api.telegram.org"):
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(bot_token=self.tg_server.token, api_url=api_url),
            BridgeConfig(mode=mode, forum_chat=forum_chat),
            Path(self.tmp.name) / "config.toml",
        )
        bot = BotApiClient(
            cfg.telegram.bot_token,
            base_url=api_url,
            state_dir=cfg.data_dir,
            http_client=self.tg_http,
            poll_timeout=0,
        )
        self.b = Bridge(cfg, bot_client=bot)
        self.b._create_interval_seconds = 0.0
        from bridge.geocoding import ReverseGeocoder
        self.b._geocoder = ReverseGeocoder(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
        self.b._card_commit_wait = 0.0
        bot._resolve_reply = self.b._resolve_bot_api_reply
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        await self.b.wx.resolve_account()
        self.b.wx_ready = True

        await self.b.bot.start()
        self.b.bot_me = await self.b.bot.get_me()
        await self.b.sync_bot_commands()
        self.b.bot.add_event_handler(
            self.b.on_bot_private, events.NewMessage(incoming=True, func=lambda e: e.is_private)
        )
        self.b.bot.add_event_handler(self.b.on_bot_callback, events.CallbackQuery())
        self.b.bot.add_event_handler(
            self.b.on_forum_message,
            events.NewMessage(incoming=True, func=lambda e: not e.is_private and e.sender_id == self.b.owner_id),
        )
        self.b.bot.add_event_handler(self.b.on_raw_update, events.Raw())

    async def asyncTearDown(self):
        await self.b.bot.disconnect()
        await self.b.close()
        self.b.store.db.close()
        await self.tg_http.aclose()
        self.tmp.cleanup()

    async def _flush_handlers(self):
        while self.b.bot._handler_tasks:
            await asyncio.gather(*list(self.b.bot._handler_tasks))

    async def _wx_event(self, mid: str, tid: str, direction: str = "incoming"):
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": mid, "threadId": tid, "origin": "live", "direction": direction},
        })

    async def test_pairing_forum_topics_restart_reply_routing_recall_and_topic_recreate(self):
        # 1) Commands registered across all 3 Bot API scopes on startup.
        cmd_scopes = [p["scope"]["type"] for m, p, _ in self.tg_server.calls if m == "setMyCommands"]
        self.assertEqual(cmd_scopes, ["default", "all_private_chats", "all_group_chats"])

        # 2) Pairing via /login CODE in private chat sets owner without personal Telegram login.
        self.b.start_pairing()
        code = self.b.pairing_code
        await self.b.bot.process_update({
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": OWNER},
                "chat": {"id": OWNER, "type": "private"},
                "text": f"/login {code}",
            },
        })
        await self._flush_handlers()
        self.assertTrue(self.b.tg_ready.is_set())
        self.assertEqual(self.b.owner_id, OWNER)

        # 3) /forum inside the forum supergroup configures forum_chat.
        await self.b.bot.process_update({
            "update_id": 2,
            "message": {
                "message_id": 11,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "title": "WeChat Hub", "is_forum": True},
                "text": "/forum",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.b.forum_chat, FORUM)

        # 4) Incoming WeChat message creates topic via createForumTopic and posts with message_thread_id (no reply_parameters).
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("m1", "wxid_bob", "hello from wechat", server="701")
        await self._wx_event("m1", "wxid_bob")
        topic_id = self.b.store.topic_for_thread("wxid_bob")[1]
        self.assertEqual(self.tg_server.topics[(FORUM, topic_id)], ("Bob", 0x6FB9F0))
        m1_send = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p.get("text") == "hello from wechat"][-1]
        self.assertEqual(m1_send.get("message_thread_id"), topic_id)
        self.assertNotIn("reply_parameters", m1_send)
        bridged_msg_id = self.b.store.tg_for_wx("wxid_bob", "m1", "701", tg_chat=FORUM)[1]

        # 5) Simulate container restart: clear BotApiClient's in-memory topic caches and verify DB-backed routing.
        self.b.bot._known_topics.clear()
        self.b.bot._msg_threads.clear()
        self.daemon.add_message("m2", "wxid_bob", "after restart", server="702")
        await self._wx_event("m2", "wxid_bob")
        m2_send = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p.get("text") == "after restart"][-1]
        self.assertEqual(m2_send.get("message_thread_id"), topic_id)
        self.assertNotIn("reply_parameters", m2_send)

        # WeChat quote reply after restart resolves BOTH message_thread_id AND reply_parameters.message_id!
        self.daemon.add_message(
            "m3", "wxid_bob", "quoting m1", type_=49, appMessageType=57, server="703",
            quote={"messageId": "m1", "serverId": "701", "embeddedText": "hello from wechat"},
        )
        await self._wx_event("m3", "wxid_bob")
        m3_send = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p.get("text") == "quoting m1"][-1]
        self.assertEqual(m3_send.get("message_thread_id"), topic_id)
        self.assertEqual(m3_send["reply_parameters"]["message_id"], bridged_msg_id)

        # 6) Owner posts in topic (Telegram attaches forum_topic_created root in reply_to_message: must NOT become quote),
        #    then replies to bridged_msg_id (MUST become quote), then runs /recall.
        await self.b.bot.process_update({
            "update_id": 3,
            "message": {
                "message_id": 201,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "reply_to_message": {"message_id": topic_id, "forum_topic_created": {"name": "Bob"}},
                "text": "plain topic msg",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.sends[-1][0]["text"], "plain topic msg")
        self.assertNotIn("quote", self.daemon.sends[-1][0])

        await self.b.bot.process_update({
            "update_id": 4,
            "message": {
                "message_id": 202,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "reply_to_message": {"message_id": bridged_msg_id, "text": "hello from wechat"},
                "text": "my reply",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "m1", "serverId": "701"})

        # Echo links localMessageId so /recall works in Bot API mode.
        sent_server = self.b.store.wx_for_tg(FORUM, 201, side="bot")[1]
        self.daemon.add_message("wx_local_201", "wxid_bob", "plain topic msg", direction="outgoing", server=sent_server)
        await self._wx_event("wx_local_201", "wxid_bob", direction="outgoing")
        self.b._recall_notice_ttl = 0.01
        calls_before_recall = len(self.tg_server.calls)
        await self.b.bot.process_update({
            "update_id": 5,
            "message": {
                "message_id": 203,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "reply_to_message": {"message_id": 201, "text": "plain topic msg"},
                "text": "/recall",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.recalls[-1][0], "wx_local_201")
        notice_msg_id = self.tg_server.next_msg_id
        await asyncio.sleep(0.05)
        recall_calls = self.tg_server.calls[calls_before_recall:]
        self.assertIn(("deleteMessages", {"chat_id": FORUM, "message_ids": [201, 203]}, []), recall_calls)
        notice_sends = [p for m, p, _ in recall_calls if m == "sendMessage" and "↩️ 已从微信撤回" in p.get("text", "")]
        self.assertEqual(len(notice_sends), 1)
        self.assertEqual(notice_sends[0].get("message_thread_id"), topic_id)
        self.assertNotIn("reply_parameters", notice_sends[0])
        self.assertIn(("deleteMessage", {"chat_id": FORUM, "message_id": notice_msg_id}, []), recall_calls)

        # 7) Deleted topic in Telegram triggers TopicDeletedError and recreates a fresh topic.
        self.tg_server.deleted_topics.add((FORUM, topic_id))
        self.daemon.add_message("m4", "wxid_bob", "recreated topic msg")
        await self._wx_event("m4", "wxid_bob")
        new_topic = self.b.store.topic_for_thread("wxid_bob")[1]
        self.assertNotEqual(new_topic, topic_id)

        # 8) /rename calls editForumTopic and handles TOPIC_NOT_MODIFIED; /status shows Bot API.
        self.daemon.threads["wxid_bob"]["displayName"] = "Bobby"
        await self.b.bot.process_update({
            "update_id": 6,
            "message": {
                "message_id": 204,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": new_topic,
                "text": "/rename",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.tg_server.topics[(FORUM, new_topic)][0], "Bobby")

        await self.b.bot.process_update({
            "update_id": 7,
            "message": {
                "message_id": 205,
                "from": {"id": OWNER},
                "chat": {"id": OWNER, "type": "private"},
                "text": "/status",
            },
        })
        await self._flush_handlers()
        status_text = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER][-1]
        self.assertIn("Bot API", status_text)

    async def test_standalone_group_callback_avatar_rename_and_supergroup_migration(self):
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.forum_chat = FORUM
        self.daemon.add_thread("wxid_bob", "Bob")
        self.tg_server.is_admin = False

        # /link Bob in standalone group -605 shows inline picker; tapping callback binds and warns non-admin.
        await self.b.bot.process_update({
            "update_id": 10,
            "message": {
                "message_id": 301,
                "from": {"id": OWNER},
                "chat": {"id": -605, "type": "group", "title": "Bob Standalone", "is_forum": False},
                "text": "/link Bob",
            },
        })
        await self._flush_handlers()
        picker_call = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == -605][-1]
        cb_data = picker_call["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        picker_msg_id = self.tg_server.next_msg_id
        self.b._cmd_notice_ttl = 0.01
        await self.b.bot.process_update({
            "update_id": 11,
            "callback_query": {
                "id": "cbq-1",
                "from": {"id": OWNER},
                "message": {"message_id": picker_msg_id, "chat": {"id": -605, "type": "group"}},
                "data": cb_data,
            },
        })
        await self._flush_handlers()
        await asyncio.sleep(0.05)
        self.assertEqual(self.b.store.topic_for_thread("wxid_bob"), (-605, 0))
        edit_call = [p for m, p, _ in self.tg_server.calls if m == "editMessageText"][-1]
        self.assertIn("设为本群<b>管理员</b>", edit_call["text"])
        self.assertTrue(any(m == "answerCallbackQuery" for m, _, _ in self.tg_server.calls))
        # Non-admin warning message must NOT be auto-deleted so the user sees the instruction.
        warn_del_ids = {
            p["message_id"] for m, p, _ in self.tg_server.calls if m == "deleteMessage" and p["chat_id"] == -605
        }
        self.assertNotIn(picker_msg_id, warn_del_ids)

        # /rename and /avatar in standalone group call setChatTitle and setChatPhoto and auto-clean cmd + reply.
        self.b._cmd_notice_ttl = 0.01
        self.daemon.threads["wxid_bob"]["displayName"] = "Bob Renamed"
        calls_before = len(self.tg_server.calls)
        await self.b.bot.process_update({
            "update_id": 12,
            "message": {
                "message_id": 302,
                "from": {"id": OWNER},
                "chat": {"id": -605, "type": "group"},
                "text": "/rename",
            },
        })
        await self.b.bot.process_update({
            "update_id": 13,
            "message": {
                "message_id": 303,
                "from": {"id": OWNER},
                "chat": {"id": -605, "type": "group"},
                "text": "/avatar",
            },
        })
        await self._flush_handlers()
        await asyncio.sleep(0.05)
        self.assertEqual(self.tg_server.chat_titles[-605], "Bob Renamed")
        self.assertTrue(any(m == "setChatPhoto" and f == "photo" for m, f, _ in self.tg_server.uploaded_files))
        del_ids = {
            p["message_id"]
            for m, p, _ in self.tg_server.calls[calls_before:]
            if m == "deleteMessage" and p["chat_id"] == -605
        }
        self.assertIn(302, del_ids)
        self.assertIn(303, del_ids)
        # Both bot confirmation replies were also scheduled and auto-deleted.
        self.assertGreaterEqual(len(del_ids), 4)

        # Group migration update (`migrate_to_chat_id`) updates SQLite bindings automatically.
        super_id = -1006050000000
        await self.b.bot.process_update({
            "update_id": 14,
            "message": {
                "message_id": 304,
                "from": {"id": OWNER},
                "chat": {"id": -605, "type": "group"},
                "migrate_to_chat_id": super_id,
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.b.store.topic_for_thread("wxid_bob"), (super_id, 0))

    async def test_media_both_directions_venue_dice_and_bot_api_size_limits(self):
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.forum_chat = FORUM
        self.daemon.add_thread("wxid_bob", "Bob")

        # 1) WeChat -> Telegram: image (sendPhoto), location (sendVenue), link card (multipart reply_markup),
        #    and >50 MB file rejected cleanly before downloading on official Bot API.
        self.daemon.add_message("img1", "wxid_bob", None, type_=3)
        self.daemon.media["img1"] = [{
            "id": "a_img1", "state": "available", "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": 100, "filename": "pic.png",
        }]
        self.daemon.media_bytes["a_img1"] = (_png(64, 64), "image/png")
        await self._wx_event("img1", "wxid_bob")
        self.assertTrue(any(m == "sendPhoto" for m, _, _ in self.tg_server.calls))

        self.daemon.add_message(
            "loc1", "wxid_bob", "故宫", type_=48,
            location={"latitude": 39.9163, "longitude": 116.3972, "name": "故宫博物院", "address": "北京市东城区"},
        )
        await self._wx_event("loc1", "wxid_bob")
        venue_call = [p for m, p, _ in self.tg_server.calls if m == "sendVenue"][-1]
        self.assertEqual(venue_call["title"], "故宫博物院")

        self.daemon.add_message("big1", "wxid_bob", None, type_=49, appMessageType=6,
                                link={"title": "huge.zip"})
        self.daemon.media["big1"] = [{
            "id": "a_big1", "state": "available", "byteLength": 60 * 1024 * 1024,
            "contentType": "application/zip", "filename": "huge.zip",
        }]
        await self._wx_event("big1", "wxid_bob")
        last_txt = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage"][-1]
        self.assertIn("50 MB", last_txt)

        # 2) Telegram -> WeChat: photo, sticker, dice, and >20 MB file rejected with Bot API download limit notice.
        topic_id = self.b.store.topic_for_thread("wxid_bob")[1]
        self.tg_server.add_file("tg_photo_1", "photos/1.jpg", _png(80, 80))
        self.tg_server.add_file("tg_stk_1", "stickers/1.webp", _webp())

        await self.b.bot.process_update({
            "update_id": 20,
            "message": {
                "message_id": 401,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "photo": [{"file_id": "tg_photo_1", "file_unique_id": "u1", "file_size": 200}],
                "caption": "look at this",
            },
        })
        await self.b.bot.process_update({
            "update_id": 21,
            "message": {
                "message_id": 402,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "sticker": {"file_id": "tg_stk_1", "file_unique_id": "u2", "is_animated": False, "is_video": False},
            },
        })
        await self.b.bot.process_update({
            "update_id": 22,
            "message": {
                "message_id": 403,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "dice": {"emoji": "🎲", "value": 5},
            },
        })
        await self.b.bot.process_update({
            "update_id": 23,
            "message": {
                "message_id": 404,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "document": {
                    "file_id": "tg_huge_doc",
                    "file_name": "big.bin",
                    "mime_type": "application/octet-stream",
                    "file_size": 25 * 1024 * 1024,
                },
            },
        })
        await self.b.bot.process_update({
            "update_id": 24,
            "message": {
                "message_id": 405,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "location": {"latitude": 31.2304, "longitude": 121.4737},
                "venue": {
                    "location": {"latitude": 31.2304, "longitude": 121.4737},
                    "title": "人民广场",
                    "address": "上海市黄浦区人民大道",
                },
            },
        })
        await self.b.bot.process_update({
            "update_id": 25,
            "message": {
                "message_id": 406,
                "from": {"id": OWNER},
                "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                "is_topic_message": True,
                "message_thread_id": topic_id,
                "location": {"latitude": 37.7955, "longitude": -122.3937},
            },
        })
        await self._flush_handlers()

        kinds = [b.get("kind") for b, _ in self.daemon.sends]
        self.assertIn("image", kinds)
        self.assertIn("sticker", kinds)
        loc_sends = [b for b, _ in self.daemon.sends if b.get("kind") == "location"]
        self.assertEqual(len(loc_sends), 2)
        self.assertEqual(loc_sends[0]["name"], "人民广场")
        self.assertEqual(loc_sends[0]["address"], "上海市黄浦区人民大道")
        self.assertEqual(loc_sends[0]["coordinateSystem"], "gcj02")
        self.assertEqual((loc_sends[0]["latitude"], loc_sends[0]["longitude"]), (31.2304, 121.4737))
        self.assertEqual((loc_sends[1]["latitude"], loc_sends[1]["longitude"]), (37.7955, -122.3937))
        self.assertEqual(loc_sends[1]["name"], "位置")
        self.assertEqual(loc_sends[1]["address"], "37.795500, -122.393700")
        self.assertEqual(loc_sends[1]["coordinateSystem"], "gcj02")
        texts = [b.get("text") for b, _ in self.daemon.sends if "text" in b]
        self.assertIn("look at this", texts)
        self.assertIn("🎲 5", texts)
        err_reply = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and "20 MB" in p.get("text", "")]
        self.assertTrue(err_reply)

    async def test_poller_offset_persistence_webhook_conflict_and_socks_client(self):
        # Verify SOCKS5 client builder succeeds (via socksio or python-socks fallback).
        socks_client = _make_http_client("socks5://127.0.0.1:7890", httpx.Timeout(5.0))
        await socks_client.aclose()

        seen_texts: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            server = FakeTelegramBotApiServer("999:POLL")
            http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
            bot = BotApiClient("999:POLL", state_dir=tmp, http_client=http, poll_timeout=0)
            bot._poll_error_delay = 0.01

            async def on_msg(ev):
                seen_texts.append(ev.raw_text)
                if ev.raw_text == "stop":
                    await bot.disconnect()

            bot.add_event_handler(on_msg, events.NewMessage(incoming=True))
            server.updates_batches = [
                (409, "Conflict: can't use getUpdates method while webhook is active"),
                [
                    {"update_id": 50, "message": {"message_id": 1, "from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": "one"}},
                    {"update_id": 51, "message": {"message_id": 2, "from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": "stop"}},
                ],
            ]
            await bot.start()
            clears_before = server.webhook_clears
            await bot.run_until_disconnected()
            self.assertGreater(server.webhook_clears, clears_before)
            self.assertEqual(seen_texts, ["one", "stop"])
            self.assertEqual((Path(tmp) / "botapi.offset").read_text(encoding="utf-8").strip(), "52")

            # A new BotApiClient on the same state_dir resumes from offset 52 and skips stale update_id < 52.
            bot2 = BotApiClient("999:POLL", state_dir=tmp, http_client=http, poll_timeout=0)
            self.assertEqual(bot2._offset, 52)
            await http.aclose()

    async def test_bot_only_groups_mode_buffering_request_chat_startgroup_and_messaging(self):
        await self.b.bot.disconnect()
        await self.b.close()
        self.b.store.db.close()
        self.tg_server.calls.clear()
        self.tg_server.uploaded_files.clear()
        await self._build_bridge(mode="groups", forum_chat=0)

        # 1) Pairing in bot-only groups mode sets owner without personal Telegram login.
        self.b.start_pairing()
        code = self.b.pairing_code
        await self.b.bot.process_update({
            "update_id": 100,
            "message": {
                "message_id": 500,
                "from": {"id": OWNER},
                "chat": {"id": OWNER, "type": "private"},
                "text": f"/login {code}",
            },
        })
        await self._flush_handlers()
        self.assertTrue(self.b.tg_ready.is_set())
        self.assertEqual(self.b.owner_id, OWNER)
        pair_reply = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER][-1]
        self.assertIn("群组模式 · 仅机器人", pair_reply)

        # 2) Unbound WeChat friend sends 3 messages (one recalled before bind):
        #    1st creates private card, 2nd & 3rd edit the SAME card in place (no spam!).
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("b1", "wxid_bob", "hello 1", server="801")
        self.daemon.add_message("b2", "wxid_bob", "to be recalled", server="802")
        self.daemon.add_message("b3", "wxid_bob", "hello 2", server="803")

        priv_sends_before = sum(1 for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER)
        await self._wx_event("b1", "wxid_bob")
        await self._wx_event("b2", "wxid_bob")
        await self._wx_event("b3", "wxid_bob")
        await self.b.handle_event({
            "cursor": "2",
            "kind": "message.recalled",
            "data": {"threadId": "wxid_bob", "messageId": "b2", "serverId": "802"},
        })
        priv_sends_after = sum(1 for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER)
        self.assertEqual(priv_sends_after - priv_sends_before, 1, "only one card sent; subsequent messages edit in place")

        card_edit = [p for m, p, _ in self.tg_server.calls if m == "editMessageText" and p["chat_id"] == OWNER][-1]
        self.assertIn("已暂存 3 条消息", card_edit["text"])
        bind_cb = card_edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        # 3) Tapping "新建 / 选择群组绑定" sends RequestChatButton (`request_chat`), and `chat_shared` binds -701,
        #    renames the group to "Bob", sets WeChat avatar, and flushes b1 & b3 (skipping recalled b2)!
        await self.b.bot.process_update({
            "update_id": 101,
            "callback_query": {
                "id": "cb-bind-1",
                "from": {"id": OWNER},
                "message": {"message_id": card_edit["message_id"], "chat": {"id": OWNER, "type": "private"}},
                "data": bind_cb,
            },
        })
        await self._flush_handlers()
        prompt_call = [
            p for m, p, _ in self.tg_server.calls
            if m == "sendMessage" and p["chat_id"] == OWNER and "keyboard" in (p.get("reply_markup") or {})
        ][-1]
        req_chat_Spec = prompt_call["reply_markup"]["keyboard"][0][0]["request_chat"]
        self.assertFalse(req_chat_Spec["chat_is_channel"])
        self.assertTrue(req_chat_Spec["bot_administrator_rights"]["can_change_info"])
        req_id = req_chat_Spec["request_id"]

        await self.b.bot.process_update({
            "update_id": 102,
            "message": {
                "message_id": 502,
                "from": {"id": OWNER},
                "chat": {"id": OWNER, "type": "private"},
                "chat_shared": {"request_id": req_id, "chat_id": -701},
            },
        })
        await self._flush_handlers()
        await asyncio.sleep(0.05)  # let background sync_avatar complete

        self.assertEqual(self.b.store.chat_for_thread("wxid_bob"), -701)
        self.assertEqual(self.tg_server.chat_titles[-701], "Bob")
        self.assertTrue(any(m == "setChatPhoto" for m, _, _ in self.tg_server.uploaded_files))
        group_texts = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == -701]
        self.assertEqual(group_texts, ["hello 1", "hello 2"])
        self.assertNotIn("to be recalled", group_texts)

        # 4) Bidirectional messaging, quotes, and /recall inside bound group -701 work via bot-side IDs.
        b1_tg_id = self.b.store.tg_for_wx("wxid_bob", "b1", "801", tg_chat=-701)[1]
        await self.b.bot.process_update({
            "update_id": 103,
            "message": {
                "message_id": 601,
                "from": {"id": OWNER},
                "chat": {"id": -701, "type": "group"},
                "reply_to_message": {"message_id": b1_tg_id, "text": "hello 1"},
                "text": "reply in group",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.sends[-1][0]["text"], "reply in group")
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "b1", "serverId": "801"})

        sent_srv = self.b.store.wx_for_tg(-701, 601, side="bot")[1]
        self.daemon.add_message("wx_echo_601", "wxid_bob", "reply in group", direction="outgoing", server=sent_srv)
        await self._wx_event("wx_echo_601", "wxid_bob", direction="outgoing")
        self.b._recall_notice_ttl = 0.01
        calls_before_recall = len(self.tg_server.calls)
        await self.b.bot.process_update({
            "update_id": 104,
            "message": {
                "message_id": 602,
                "from": {"id": OWNER},
                "chat": {"id": -701, "type": "group"},
                "reply_to_message": {"message_id": 601, "text": "reply in group"},
                "text": "/recall",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.recalls[-1][0], "wx_echo_601")
        notice_msg_id = self.tg_server.next_msg_id
        await asyncio.sleep(0.05)
        recall_calls = self.tg_server.calls[calls_before_recall:]
        self.assertIn(("deleteMessages", {"chat_id": -701, "message_ids": [601, 602]}, []), recall_calls)
        notice_sends = [p for m, p, _ in recall_calls if m == "sendMessage" and "↩️ 已从微信撤回" in p.get("text", "")]
        self.assertEqual(len(notice_sends), 1)
        self.assertNotIn("reply_parameters", notice_sends[0])
        self.assertIn(("deleteMessage", {"chat_id": -701, "message_id": notice_msg_id}, []), recall_calls)

        # 5) Binding a WeChat group via `?startgroup=wx_<tok>` (`/start@mybot wx_<tok>`) in group -702.
        self.daemon.add_thread("999@chatroom", "Family", kind="group")
        self.daemon.add_message("g1", "999@chatroom", "dinner ready", sender="wxid_alice")
        await self._wx_event("g1", "999@chatroom")
        fam_card = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER][-1]
        sg_url = fam_card["reply_markup"]["inline_keyboard"][1][0]["url"]
        sg_param = sg_url.split("startgroup=", 1)[1]

        await self.b.bot.process_update({
            "update_id": 105,
            "message": {
                "message_id": 610,
                "from": {"id": OWNER},
                "chat": {"id": -702, "type": "group", "title": "1"},
                "text": f"/start@mybot {sg_param}",
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.b.store.chat_for_thread("999@chatroom"), -702)
        self.assertEqual(self.tg_server.chat_titles[-702], "👥 Family")
        fam_texts = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == -702]
        self.assertTrue(any("dinner ready" in t for t in fam_texts))

        # 6) Incoming WeChat call from an unbound contact is delivered to private chat so user can reject immediately.
        self.daemon.add_thread("wxid_caller", "Caller")
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {
                "callId": "call-unbound-1",
                "revision": 1,
                "kind": "direct",
                "callType": "voice",
                "callerId": "wxid_caller",
            },
        })
        call_cards = [
            p for m, p, _ in self.tg_server.calls
            if m == "sendMessage" and p["chat_id"] == OWNER and "微信语音来电" in p.get("text", "")
        ]
        self.assertEqual(len(call_cards), 1)

        # 7) Photo-backed stranger contact card in Bot API mode uses sendPhoto + editMessageReplyMarkup on add-friend tap.
        self.daemon.add_message(
            "g_card", "999@chatroom", "[Shared contact]\nEva", type_=42, sender="wxid_alice", server="7001",
            summary={
                "kind": "contact_card", "cardKind": "personal", "nickname": "Eva", "alias": "eva_wx",
                "region": "Beijing", "avatarAvailable": True, "recipientRef": "botapi-ref-1",
            },
        )
        self.daemon.card_avatars["g_card"] = (_png(96, 96), "image/png")
        await self._wx_event("g_card", "999@chatroom")
        photo_call = [p for m, p, _ in self.tg_server.calls if m == "sendPhoto" and p["chat_id"] == -702][-1]
        self.assertIn("微信号：<code>eva_wx</code>", photo_call["caption"])
        cb_data = photo_call["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        await self.b.bot.process_update({
            "update_id": 106,
            "callback_query": {
                "id": "cb_card_1",
                "from": {"id": OWNER},
                "message": {"message_id": self.tg_server.next_msg_id, "chat": {"id": -702, "type": "group"}},
                "data": cb_data,
            },
        })
        await self._flush_handlers()
        self.assertEqual(self.daemon.request_calls[-1][:3],
                         ("POST", "contact-requests", {"recipientRef": "botapi-ref-1", "message": ""}))
        markup_edits = [p for m, p, _ in self.tg_server.calls if m == "editMessageReplyMarkup"]
        self.assertEqual(len(markup_edits), 1)
        self.assertEqual(
            markup_edits[-1]["reply_markup"]["inline_keyboard"][0][0]["text"],
            "📨 已发送好友请求",
        )

    async def test_bot_api_contact_card_open_chat_invite_link_and_cache(self):
        await self.b.bot.disconnect()
        await self.b.close()
        self.b.store.db.close()
        self.tg_server.calls.clear()
        self.tg_server.uploaded_files.clear()
        await self._build_bridge(mode="groups", forum_chat=0)
        self.b.owner_id = OWNER
        self.b.store.set("owner_id", str(OWNER))
        self.b.wx_ready = True
        self.b.tg_ready.set()

        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -701, "Alice")
        self.daemon.add_contact("wxid_demo_chen", "陈示例", nickname="星河", remark="陈示例", relation="friend")
        self.b.store.link("wxid_demo_chen", -702, "陈示例")

        # Ubuntu CI runners have no CJK system fonts, so mock PNG contact-card rendering here
        # (real font & no-CJK fallback rendering is tested directly in test_stickers_cards.py).
        with mock.patch("bridge.cards.render_contact_card", return_value=_png(800, 220, (255, 255, 255))):
            # 1) No invite link in getChat yet -> BotApiClient calls exportChatInviteLink once, attaches URL button
            self.daemon.add_message(
                "m_botapi_card1", "wxid_alice", "[Shared contact]\n星河", type_=42, sender="wxid_alice", server="8001",
                summary={"kind": "contact_card", "cardKind": "personal", "nickname": "星河", "contactId": "wxid_demo_chen"},
            )
            await self._wx_event("m_botapi_card1", "wxid_alice")
            card_call = [p for m, p, _ in self.tg_server.calls if m == "sendPhoto" and p["chat_id"] == -701][-1]
            btn = card_call["reply_markup"]["inline_keyboard"][0][0]
            self.assertEqual(btn, {"text": "💬 打开聊天", "url": "https://t.me/+botapi_702"})
            export_calls = [p for m, p, _ in self.tg_server.calls if m == "exportChatInviteLink"]
            self.assertEqual(len(export_calls), 1)

            # 2) Another group that already has invite_link in getChat -> reuses it without calling exportChatInviteLink
            self.daemon.add_contact("wxid_bob", "Bob", relation="friend")
            self.b.store.link("wxid_bob", -703, "Bob")
            self.tg_server.chat_invite_links[-703] = "https://t.me/+existing_bot_703"
            self.daemon.add_message(
                "m_botapi_card2", "wxid_alice", "[Shared contact]\nBob", type_=42, sender="wxid_alice", server="8002",
                summary={"kind": "contact_card", "cardKind": "personal", "nickname": "Bob", "contactId": "wxid_bob"},
            )
            await self._wx_event("m_botapi_card2", "wxid_alice")
            card_call2 = [p for m, p, _ in self.tg_server.calls if m == "sendPhoto" and p["chat_id"] == -701][-1]
            self.assertEqual(
                card_call2["reply_markup"]["inline_keyboard"][0][0],
                {"text": "💬 打开聊天", "url": "https://t.me/+existing_bot_703"},
            )
            export_calls2 = [p for m, p, _ in self.tg_server.calls if m == "exportChatInviteLink"]
            self.assertEqual(len(export_calls2), 1)

            # 3) Unbound friend card in bot-only groups mode -> tapping "发起聊天（建群）" must NOT edit card caption;
            #    it sends the group-bind prompt to the owner's private chat instead.
            self.daemon.add_contact("wxid_unbound", "Unbound", relation="friend")
            self.daemon.add_thread("wxid_unbound", "Unbound")
            self.daemon.add_message(
                "m_botapi_card3", "wxid_alice", "[Shared contact]\nUnbound", type_=42, sender="wxid_alice", server="8003",
                summary={"kind": "contact_card", "cardKind": "personal", "nickname": "Unbound", "contactId": "wxid_unbound"},
            )
            await self._wx_event("m_botapi_card3", "wxid_alice")
            card_call3 = [p for m, p, _ in self.tg_server.calls if m == "sendPhoto" and p["chat_id"] == -701][-1]
            cb_data3 = card_call3["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            edits_before = [c for c in self.tg_server.calls if c[0] in ("editMessageText", "editMessageCaption")]
            await self.b.bot.process_update({
                "update_id": 201,
                "callback_query": {
                    "id": "cb_card_bind_1",
                    "from": {"id": OWNER},
                    "message": {"message_id": self.tg_server.next_msg_id, "chat": {"id": -701, "type": "group"}},
                    "data": cb_data3,
                },
            })
            await self._flush_handlers()
            edits_after = [c for c in self.tg_server.calls if c[0] in ("editMessageText", "editMessageCaption")]
            self.assertEqual(len(edits_after), len(edits_before))
            owner_msgs = [p["text"] for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER]
            self.assertTrue(any("Unbound" in t and "绑定 Telegram 群" in t for t in owner_msgs))

            # 4) /card in bot-only groups mode deletes /card + confirm message and sends rendered card via bot with URL button
            self.daemon.contacts["wxid_demo_chen"]["alias"] = "demo_chen_01"
            await self.b.bot.process_update({
                "update_id": 202,
                "message": {
                    "message_id": 910,
                    "from": {"id": OWNER},
                    "chat": {"id": -701, "type": "group"},
                    "text": "/card 陈示例",
                },
            })
            await self._flush_handlers()
            confirm_call = [
                p for m, p, _ in self.tg_server.calls
                if m == "sendMessage" and p["chat_id"] == -701 and "确认向当前会话发送" in p.get("text", "")
            ][-1]
            confirm_msg_id = self.tg_server.next_msg_id
            send_cb = confirm_call["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            await self.b.bot.process_update({
                "update_id": 203,
                "callback_query": {
                    "id": "cb_card_send_botapi",
                    "from": {"id": OWNER},
                    "message": {"message_id": confirm_msg_id, "chat": {"id": -701, "type": "group"}},
                    "data": send_cb,
                },
            })
            await self._flush_handlers()
            deleted_ids = {
                p["message_id"] for m, p, _ in self.tg_server.calls if m == "deleteMessage" and p["chat_id"] == -701
            }
            self.assertIn(910, deleted_ids)
            self.assertIn(confirm_msg_id, deleted_ids)
            bot_card_photo = [p for m, p, _ in self.tg_server.calls if m == "sendPhoto" and p["chat_id"] == -701][-1]
            self.assertEqual(bot_card_photo.get("caption"), "微信号：<code>demo_chen_01</code>")
            self.assertEqual(
                bot_card_photo["reply_markup"]["inline_keyboard"][0][0],
                {"text": "💬 打开聊天", "url": "https://t.me/+botapi_702"},
            )

    async def test_send_video_with_official_cover_and_legacy_server_fallback(self):
        import io
        from telethon import errors
        from telethon.tl import types

        video_bytes = b"\x00\x00\x00\x18ftypmp42VIDEO_DATA"
        thumb_bytes = b"\xff\xd8\xff\xe0THUMB_DATA\xff\xd9"
        cover_bytes = b"\xff\xd8\xff\xe0COVER_DATA\xff\xd9"

        # 1) Bot API sendVideo uploads both `thumbnail` and `cover` (`attach://cover`)
        vf = io.BytesIO(video_bytes)
        vf.name = "channels-video.mp4"
        tf = io.BytesIO(thumb_bytes)
        tf.name = "thumb.jpg"
        cf = io.BytesIO(cover_bytes)
        cf.name = "cover.jpg"
        await self.b.bot.send_file(
            FORUM, vf,
            caption="🎬 <b>视频号 · 测试</b>\n<blockquote expandable>长文案内容</blockquote>",
            parse_mode="html",
            supports_streaming=True,
            mime_type="video/mp4",
            attributes=[types.DocumentAttributeVideo(duration=13.0, w=720, h=1280, supports_streaming=True)],
            thumb=tf,
            cover=cf,
        )
        vid_call = [p for m, p, _ in self.tg_server.calls if m == "sendVideo"][-1]
        self.assertEqual(vid_call.get("cover"), "attach://cover")
        self.assertEqual(vid_call.get("parse_mode"), "HTML")
        self.assertIn("<blockquote expandable>", vid_call.get("caption", ""))
        recent_files = {f: b for m, f, b in self.tg_server.uploaded_files[-3:] if m == "sendVideo"}
        self.assertEqual(recent_files["video"], video_bytes)
        self.assertEqual(recent_files["thumbnail"], thumb_bytes)
        self.assertEqual(recent_files["cover"], cover_bytes)

        # 2) Legacy Bot API server rejecting `cover` with 400 retries cleanly with video + thumbnail intact
        orig_api = self.b.bot._api
        cover_calls = 0

        async def flaky_cover_api(method, *, data=None, files=None, **kw):
            nonlocal cover_calls
            if method == "sendVideo" and data and "cover" in data:
                cover_calls += 1
                raise errors.BadRequestError(request=None, message="Bad Request: unsupported cover parameter")
            return await orig_api(method, data=data, files=files, **kw)

        vf2 = io.BytesIO(video_bytes)
        vf2.name = "channels-video.mp4"
        tf2 = io.BytesIO(thumb_bytes)
        tf2.name = "thumb.jpg"
        cf2 = io.BytesIO(cover_bytes)
        cf2.name = "cover.jpg"
        self.b.bot._api = flaky_cover_api
        try:
            await self.b.bot.send_file(
                FORUM, vf2,
                supports_streaming=True,
                mime_type="video/mp4",
                thumb=tf2,
                cover=cf2,
            )
        finally:
            self.b.bot._api = orig_api

        self.assertEqual(cover_calls, 1)
        retry_call = [p for m, p, _ in self.tg_server.calls if m == "sendVideo"][-1]
        self.assertNotIn("cover", retry_call)
        retry_files = {f: b for m, f, b in self.tg_server.uploaded_files[-2:] if m == "sendVideo"}
        self.assertEqual(retry_files["video"], video_bytes)
        self.assertEqual(retry_files["thumbnail"], thumb_bytes)

    async def test_send_media_group_for_photo_album(self):
        import io
        import json

        pics = []
        raw_pics = []
        for idx, col in enumerate(((220, 40, 60), (40, 180, 90), (40, 90, 220))):
            b = _png(64, 64, col)
            raw_pics.append(b)
            f = io.BytesIO(b)
            f.name = f"xhs-{idx + 1}.png"
            pics.append(f)

        sent_msgs = await self.b.bot.send_file(
            FORUM,
            pics,
            caption="📕 <b>小红书 · 小王</b>\n<blockquote><b>周末探店</b>\n人均50</blockquote>",
            parse_mode="html",
            force_document=False,
        )
        self.assertIsInstance(sent_msgs, list)
        self.assertEqual(len(sent_msgs), 3)
        mg_call = [p for m, p, _ in self.tg_server.calls if m == "sendMediaGroup"][-1]
        self.assertNotIn("reply_markup", mg_call)
        media_spec = json.loads(mg_call["media"]) if isinstance(mg_call["media"], str) else mg_call["media"]
        self.assertEqual(len(media_spec), 3)
        self.assertEqual([m["media"] for m in media_spec], ["attach://photo_0", "attach://photo_1", "attach://photo_2"])
        self.assertIn("周末探店", media_spec[0]["caption"])
        self.assertEqual(media_spec[0]["parse_mode"], "HTML")
        self.assertNotIn("caption", media_spec[1])
        self.assertNotIn("caption", media_spec[2])
        mg_files = {f: b for m, f, b in self.tg_server.uploaded_files[-3:] if m == "sendMediaGroup"}
        self.assertEqual([mg_files["photo_0"], mg_files["photo_1"], mg_files["photo_2"]], raw_pics)

    async def test_persistent_private_webapp_keyboard_serialization_and_restore(self):
        from telethon.tl import types as tl_types

        from bridge.botapi import serialize_buttons
        from bridge.webapp import WebApp

        # 1) Plain text fallback when web_app is unset
        kb_plain = self.b._private_keyboard()
        rm_plain = serialize_buttons(kb_plain)
        self.assertEqual(
            rm_plain,
            {
                "keyboard": [[{"text": "朋友圈"}, {"text": "通讯录"}, {"text": "我"}]],
                "resize_keyboard": True,
                "is_persistent": True,
            },
        )

        # 2) HTTPS WebApp mode produces SimpleWebView reply keyboard buttons (never inline)
        wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "app")
        self.b.web_app = wa
        try:
            kb_wa = self.b._private_keyboard()
            rm_wa = serialize_buttons(kb_wa)
            self.assertTrue(rm_wa["resize_keyboard"])
            self.assertTrue(rm_wa["is_persistent"])
            row = rm_wa["keyboard"][0]
            self.assertEqual([b["text"] for b in row], ["朋友圈", "通讯录", "我"])
            self.assertTrue(row[0]["web_app"]["url"].startswith("https://example.com/wxcall/moments/feed?sig="))
            self.assertTrue(row[1]["web_app"]["url"].startswith("https://example.com/wxcall/directory/main?sig="))
            self.assertTrue(row[2]["web_app"]["url"].startswith("https://example.com/wxcall/me/self?sig="))

            # List-of-lists with ButtonTypeSimpleWebView also serializes to reply keyboard (not inline_keyboard)
            rm_list = serialize_buttons([[
                tl_types.KeyboardButton(text="朋友圈", type=tl_types.ButtonTypeSimpleWebView(url="https://example.com/m")),
            ]])
            self.assertIn("keyboard", rm_list)
            self.assertEqual(rm_list["keyboard"][0][0]["web_app"]["url"], "https://example.com/m")

            # 3) Private /status sends persistent WebApp keyboard; cancelling group selection restores it
            self.b.owner_id = OWNER
            self.b.tg_ready.set()
            await self.b.bot.process_update({
                "update_id": 901,
                "message": {
                    "message_id": 910,
                    "from": {"id": OWNER},
                    "chat": {"id": OWNER, "type": "private"},
                    "text": "/status",
                },
            })
            await self._flush_handlers()
            status_call = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER][-1]
            self.assertEqual(status_call["reply_markup"], rm_wa)

            await self.b.bot.process_update({
                "update_id": 902,
                "message": {
                    "message_id": 911,
                    "from": {"id": OWNER},
                    "chat": {"id": OWNER, "type": "private"},
                    "text": "❌ 取消选群",
                },
            })
            await self._flush_handlers()
            cancel_call = [p for m, p, _ in self.tg_server.calls if m == "sendMessage" and p["chat_id"] == OWNER][-1]
            self.assertIn("已取消选群", cancel_call["text"])
            self.assertEqual(cancel_call["reply_markup"], rm_wa)
        finally:
            self.b.web_app = None

    async def test_bot_incoming_message_preserves_media_group_id(self):
        from bridge.botapi import BotIncomingMessage

        grouped = BotIncomingMessage(
            self.b.bot,
            {
                "message_id": 501,
                "date": 1700000000,
                "media_group_id": "1372617360001",
                "photo": [{"file_id": "p1", "file_unique_id": "u1", "file_size": 100}],
                "caption": "一套图",
            },
        )
        single = BotIncomingMessage(
            self.b.bot,
            {
                "message_id": 502,
                "date": 1700000001,
                "photo": [{"file_id": "p2", "file_unique_id": "u2", "file_size": 100}],
            },
        )
        self.assertEqual(grouped.grouped_id, "1372617360001")
        self.assertIsNone(single.grouped_id)

    async def test_send_media_group_supports_mixed_photo_and_video_album(self):
        import io
        import json

        from bridge.botapi import AlbumMediaItem

        pic = _png(64, 64, (220, 40, 60))
        vid = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        thumb = _png(32, 32, (10, 20, 30))

        pic_f = io.BytesIO(pic)
        pic_f.name = "p1.png"
        vid_f = io.BytesIO(vid)
        vid_f.name = "v1.mp4"
        thumb_f = io.BytesIO(thumb)
        thumb_f.name = "thumb.jpg"

        sent_msgs = await self.b.bot.send_file(
            FORUM,
            [
                AlbumMediaItem(file=pic_f, kind="photo", mime_type="image/png"),
                AlbumMediaItem(
                    file=vid_f,
                    kind="video",
                    mime_type="video/mp4",
                    width=720,
                    height=1280,
                    duration=12,
                    supports_streaming=True,
                    thumb=thumb_f,
                ),
            ],
            caption=["<b>Alice</b>", ""],
            parse_mode="html",
        )
        self.assertIsInstance(sent_msgs, list)
        self.assertEqual(len(sent_msgs), 2)
        mg_call = [p for m, p, _ in self.tg_server.calls if m == "sendMediaGroup"][-1]
        media_spec = json.loads(mg_call["media"]) if isinstance(mg_call["media"], str) else mg_call["media"]
        self.assertEqual(len(media_spec), 2)
        self.assertEqual(media_spec[0]["type"], "photo")
        self.assertEqual(media_spec[0]["media"], "attach://photo_0")
        self.assertEqual(media_spec[0]["caption"], "<b>Alice</b>")
        self.assertEqual(media_spec[0]["parse_mode"], "HTML")
        self.assertEqual(media_spec[1]["type"], "video")
        self.assertEqual(media_spec[1]["media"], "attach://video_1")
        self.assertTrue(media_spec[1]["supports_streaming"])
        self.assertEqual(media_spec[1]["width"], 720)
        self.assertEqual(media_spec[1]["height"], 1280)
        self.assertEqual(media_spec[1]["duration"], 12)
        self.assertEqual(media_spec[1]["thumbnail"], "attach://thumb_1")
        self.assertNotIn("caption", media_spec[1])
        mg_files = {f: b for m, f, b in self.tg_server.uploaded_files[-3:] if m == "sendMediaGroup"}
        self.assertEqual(mg_files["photo_0"], pic)
        self.assertEqual(mg_files["video_1"], vid)
        self.assertEqual(mg_files["thumb_1"], thumb)

    async def test_botapi_bidirectional_media_group_end_to_end(self):
        import asyncio
        import json

        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.forum_chat = FORUM
        self.b.store.link_topic("wxid_alice", FORUM, 4001, "Alice")
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.b._tg_album_debounce = 0.03
        self.b._wx_group_idle = 0.04

        # 1) WeChat -> Telegram via BotApiClient sendMediaGroup (mixed photo + video)
        self.daemon.add_message(
            "bm1", "wxid_alice", "", type_=3, sender="wxid_alice", server="9101",
            mediaGroup={"id": "botgrp-1", "count": 2, "type": 1},
        )
        self.daemon.add_message(
            "bm2", "wxid_alice", "", type_=43, sender="wxid_alice", server="9102",
            mediaGroup={"id": "botgrp-1", "count": 2, "type": 1},
        )
        self.daemon.media["bm1"] = [{"id": "ba1", "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
        self.daemon.media["bm2"] = [{"id": "ba2", "kind": "video", "variant": "normal", "state": "available", "sizeBytes": 200}]
        self.daemon.media_bytes["ba1"] = (_png(64, 64, (200, 30, 30)), "image/png")
        self.daemon.media_bytes["ba2"] = (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", "video/mp4")

        async def _drain_bg() -> None:
            while True:
                pending = [t for t in list(self.b._bg_tasks) if not t.done()]
                if not pending:
                    await asyncio.sleep(0)
                    pending = [t for t in list(self.b._bg_tasks) if not t.done()]
                    if not pending:
                        break
                await asyncio.gather(*pending, return_exceptions=True)

        await self.b.on_wx_message("bm1", "live")
        await self.b.on_wx_message("bm2", "live")
        await _drain_bg()

        mg_call = [p for m, p, _ in self.tg_server.calls if m == "sendMediaGroup"][-1]
        media_spec = json.loads(mg_call["media"]) if isinstance(mg_call["media"], str) else mg_call["media"]
        self.assertEqual([m["type"] for m in media_spec], ["photo", "video"])
        self.assertEqual(int(mg_call["message_thread_id"]), 4001)

        # 2) Telegram Bot API incoming media_group_id (3 photos) -> WeChat media_batch (asSet=True)
        for idx, fid in enumerate(("tg_f1", "tg_f2", "tg_f3")):
            self.tg_server.files[fid] = (f"photos/{fid}.jpg", _png(48, 48, (idx * 60, 80, 120)))
            await self.b.bot.process_update({
                "update_id": 950 + idx,
                "message": {
                    "message_id": 960 + idx,
                    "date": 1700000100 + idx,
                    "from": {"id": OWNER},
                    "chat": {"id": FORUM, "type": "supergroup", "is_forum": True},
                    "is_topic_message": True,
                    "message_thread_id": 4001,
                    "media_group_id": "tg-bot-album-1",
                    "photo": [{"file_id": fid, "file_unique_id": f"u-{fid}", "file_size": 100}],
                },
            })
        await self._flush_handlers()
        await _drain_bg()

        batch_sends = [b for b, _ in self.daemon.sends if b.get("kind") == "media_batch"]
        self.assertEqual(len(batch_sends), 1)
        self.assertTrue(batch_sends[0]["asSet"])
        self.assertEqual(len(batch_sends[0]["items"]), 3)

    async def test_bot_api_edit_message_media_replaces_photo_and_buttons(self):
        from telethon import Button
        import io

        buf = io.BytesIO(_png(64, 32, (175, 110, 42)))
        buf.name = "red-packet-card.png"
        edited = await self.b.bot.edit_message(
            FORUM,
            777,
            "<b>小王：</b>",
            file=buf,
            parse_mode="html",
            buttons=[[Button.inline("🧧 查看红包详情", b"rpv:abc123")]],
        )
        self.assertEqual(edited.id, 777)
        media_calls = [(p, f) for m, p, f in self.tg_server.calls if m == "editMessageMedia"]
        self.assertEqual(len(media_calls), 1)
        params, files = media_calls[0]
        self.assertEqual(int(params["chat_id"]), FORUM)
        self.assertEqual(int(params["message_id"]), 777)
        media_spec = json.loads(params["media"]) if isinstance(params["media"], str) else params["media"]
        self.assertEqual(media_spec["type"], "photo")
        self.assertEqual(media_spec["media"], "attach://media")
        self.assertEqual(media_spec["caption"], "<b>小王：</b>")
        self.assertEqual(media_spec["parse_mode"], "HTML")
        rm = json.loads(params["reply_markup"]) if isinstance(params["reply_markup"], str) else params["reply_markup"]
        self.assertEqual(rm["inline_keyboard"][0][0]["text"], "🧧 查看红包详情")
        self.assertIn("media", files)
        uploaded = {f: b for m, f, b in self.tg_server.uploaded_files if m == "editMessageMedia"}
        self.assertTrue(uploaded["media"].startswith(b"\x89PNG"))


class BotApiResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_retries_transient_connect_and_protocol_errors_and_rewinds_multipart_streams(self):
        import io
        from bridge import botapi

        server = FakeTelegramBotApiServer("777:RETRY")
        attempts: dict[str, int] = {}

        def flaky_handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            attempts[method] = attempts.get(method, 0) + 1
            if method == "sendMessage" and attempts[method] == 1:
                raise httpx.ConnectError("connection reset", request=request)
            if method == "sendPhoto" and attempts[method] == 1:
                raise httpx.RemoteProtocolError("server disconnected", request=request)
            return server.handler(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(flaky_handler))
        bot = BotApiClient("777:RETRY", http_client=http)
        try:
            with mock.patch.object(botapi.asyncio, "sleep", new_callable=mock.AsyncMock) as mock_sleep:
                msg = await bot.send_message(12345, "hello retry")
                self.assertEqual(msg.message, "hello retry")
                self.assertEqual(attempts["sendMessage"], 2)

                png = _png(32, 32, (10, 120, 200))
                buf = io.BytesIO(png)
                buf.name = "retry.png"
                sent_photo = await bot.send_file(12345, buf, caption="pic retry")
                self.assertEqual(sent_photo.id, server.next_msg_id)
                self.assertEqual(attempts["sendPhoto"], 2)

            self.assertEqual(mock_sleep.await_count, 2)
            uploaded_photos = [b for m, f, b in server.uploaded_files if m == "sendPhoto" and f == "photo"]
            self.assertEqual(uploaded_photos[-1], png)
        finally:
            await bot.disconnect()
            await http.aclose()

    async def test_api_retries_read_timeout_only_for_idempotent_methods(self):
        from bridge import botapi

        server = FakeTelegramBotApiServer("777:IDEMP")
        attempts: dict[str, int] = {}

        def timeout_handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            attempts[method] = attempts.get(method, 0) + 1
            if method in ("getChat", "editMessageText") and attempts[method] == 1:
                raise httpx.ReadTimeout("timed out reading response", request=request)
            if method == "sendMessage":
                raise httpx.ReadTimeout("timed out after send", request=request)
            return server.handler(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
        bot = BotApiClient("777:IDEMP", http_client=http)
        try:
            with mock.patch.object(botapi.asyncio, "sleep", new_callable=mock.AsyncMock) as mock_sleep:
                chat = await bot.get_entity(FORUM)
                self.assertEqual(chat.id, FORUM)
                self.assertEqual(attempts["getChat"], 2)

                edited = await bot.edit_message(FORUM, 42, "updated")
                self.assertEqual(edited.message, "updated")
                self.assertEqual(attempts["editMessageText"], 2)

                # Non-idempotent sendMessage must NOT retry on ReadTimeout (risk of duplicate posts).
                with self.assertRaises(httpx.ReadTimeout):
                    await bot.send_message(FORUM, "no dup")
                self.assertEqual(attempts["sendMessage"], 1)

            self.assertEqual(mock_sleep.await_count, 2)
        finally:
            await bot.disconnect()
            await http.aclose()

    async def test_poller_coalesces_atomic_offset_writes_per_batch_without_temp_leaks(self):
        from bridge import botapi

        with tempfile.TemporaryDirectory() as tmp:
            server = FakeTelegramBotApiServer("777:OFF")
            http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
            bot = BotApiClient("777:OFF", state_dir=tmp, http_client=http, poll_timeout=0)
            seen: list[str] = []

            async def on_msg(ev):
                seen.append(ev.raw_text)
                if ev.raw_text == "three":
                    await bot.disconnect()

            bot.add_event_handler(on_msg, events.NewMessage(incoming=True))
            server.updates_batches = [[
                {"update_id": 100, "message": {"message_id": 1, "from": {"id": 9}, "chat": {"id": 9, "type": "private"}, "text": "one"}},
                {"update_id": 101, "message": {"message_id": 2, "from": {"id": 9}, "chat": {"id": 9, "type": "private"}, "text": "two"}},
                {"update_id": 102, "message": {"message_id": 3, "from": {"id": 9}, "chat": {"id": 9, "type": "private"}, "text": "three"}},
            ]]

            await bot.start()
            with mock.patch.object(botapi, "_write_offset_atomic", wraps=botapi._write_offset_atomic) as spy_write:
                await bot.run_until_disconnected()

            self.assertEqual(seen, ["one", "two", "three"])
            # 3 updates in one getUpdates batch -> coalesced into a single atomic disk write!
            self.assertEqual(spy_write.call_count, 1)
            self.assertEqual((Path(tmp) / "botapi.offset").read_text(encoding="utf-8").strip(), "103")
            # No leftover temp files in state_dir.
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["botapi.offset"])
            await http.aclose()

    async def test_local_mode_download_and_upload_file_offload_disk_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / "local_in.bin"
            dst_path = Path(tmp) / "local_out.bin"
            payload = b"self-hosted-bot-api-local-bytes"
            src_path.write_bytes(payload)

            server = FakeTelegramBotApiServer("777:LOCAL")
            server.add_file("local_fid", str(src_path), payload)
            http = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
            bot = BotApiClient("777:LOCAL", base_url="http://127.0.0.1:8081", http_client=http)
            try:
                raw = await bot.download_file_by_id("local_fid", file=bytes)
                self.assertEqual(raw, payload)

                out = await bot.download_file_by_id("local_fid", file=str(dst_path))
                self.assertEqual(out, str(dst_path))
                self.assertEqual(dst_path.read_bytes(), payload)

                blob = await bot.upload_file(src_path, file_name="local_in.bin")
                self.assertEqual(blob.data, payload)
                self.assertEqual(blob.name, "local_in.bin")
            finally:
                await bot.disconnect()
                await http.aclose()


if __name__ == "__main__":
    unittest.main()
