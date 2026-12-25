"""Tests for WeChat video calling support (WebApp + Calls Protocol v3 + Telegram commands)."""
from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from aiohttp import WSMsgType
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.wechat import (
    WXCM_KIND_H264,
    WXCM_KIND_JPEG,
    decode_wxcm_frame,
)
from tests.fakes import FakeBot, FakeUser, _FakeCallsSocket, _button_texts, _button_urls, tg_event
from tests.test_groups import GroupDaemon
from tests.test_v3_compat import _FakeV3MediaSocket


class Wxv1BrowserCodecTests(unittest.TestCase):
    def test_wxv1_pack_unpack_roundtrip_and_rejects_audio_pcm(self):
        from bridge.webapp import WXV1_MAGIC, decode_wxv1_frame, encode_wxv1_frame

        payload = b"\x00\x00\x00\x01\x67\x42\x00\x1e"
        raw = encode_wxv1_frame(
            track_or_gen=65538,
            kind=WXCM_KIND_H264,
            flags=0x05,  # keyframe + 90 deg CW rotation
            timestamp_micros=123_456_789,
            payload=payload,
        )
        self.assertTrue(raw.startswith(WXV1_MAGIC))
        self.assertEqual(len(raw), 20 + len(payload))

        parsed = decode_wxv1_frame(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["kind"], WXCM_KIND_H264)
        self.assertEqual(parsed["flags"], 0x05)
        self.assertEqual(parsed["id"], 65538)
        self.assertEqual(parsed["timestampMicros"], 123_456_789)
        self.assertEqual(parsed["payload"], payload)

        # Ordinary PCM audio bytes must NOT parse as WXV1 video
        pcm = struct.pack("<320h", *([0] * 320))
        self.assertIsNone(decode_wxv1_frame(pcm))
        # Truncated or empty-payload WXV1 must be rejected
        self.assertIsNone(decode_wxv1_frame(raw[:20]))
        self.assertIsNone(decode_wxv1_frame(raw[:10]))


class CallWebVideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(
                web_app_url="http://127.0.0.1/wxcall", web_app_listen="127.0.0.1:0",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = GroupDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.owner_id = 999
        await self.b.wx.resolve_account()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        self.media = _FakeV3MediaSocket()
        self.ready_payload: dict = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480, "maxFps": 15,
                            "bitrateKbps": 600}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65538, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
        }

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            return self.media, self.ready_payload

        self.b.wx.call_media = call_media
        await self.b.web_app.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-v3", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "directVideo": True,
                "conferenceCreate": True, "conferenceJoin": True, "conferenceInvite": True,
                "conferenceAudio": True, "conferenceVideo": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "videoCapabilities": {
                "sendCodecs": ["h265", "h264", "jpeg"],
                "receiveCodecs": ["h265", "h264", "jpeg"],
                "maxWidth": 640, "maxHeight": 480, "maxFps": 15,
            },
        })

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _page(self, token: str, video_caps: dict | None = None):
        ws = await self.http.ws_connect(self.base + "/ws")
        hello: dict = {"type": "auth", "token": token, "initData": ""}
        if video_caps is not None:
            hello["videoCaps"] = video_caps
        await ws.send_json(hello)
        return ws

    async def _next_json(self, ws, mtype: str = "state", pred=lambda m: True, timeout: float = 2.0) -> dict:
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if msg.type != WSMsgType.TEXT:
                continue
            m = json.loads(msg.data)
            if m.get("type") == mtype and pred(m):
                return m

    async def _next_bin(self, ws, timeout: float = 2.0) -> bytes:
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if msg.type == WSMsgType.BINARY:
                return msg.data

    async def _until(self, cond, timeout: float = 2.0):
        for _ in range(int(timeout / 0.01)):
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met")

    async def test_answer_direct_video_call_relays_video_camera_toggle_and_keyframes(self):
        from bridge.webapp import decode_wxv1_frame, encode_wxv1_frame

        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                async def offered():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.offered", "offer": {
                        "callId": "vid-1", "revision": 2, "kind": "direct", "callType": "video",
                        "callerId": "wxid_alice"}})
                asyncio.create_task(offered())
            elif cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-1", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-1", "ownerToken": "own-vid"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.pending", "offer": {
            "callId": "vid-1", "revision": 1, "kind": "direct", "callType": "video",
            "callerId": "wxid_alice", "phase": "waiting_for_ready"}})

        msg = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(msg), ["📹 接听", "📵 拒接"])
        token = _button_urls(msg)[0].rsplit("/", 1)[1]

        browser_vcaps = {
            "sendCodecs": ["h264", "jpeg"],
            "receiveCodecs": ["h264", "jpeg"],
            "maxWidth": 640, "maxHeight": 480, "maxFps": 15,
        }
        ws = await self._page(token, video_caps=browser_vcaps)
        try:
            st0 = await self._next_json(ws)
            self.assertEqual((st0["phase"], st0["answerable"], st0["videoCall"]), ("ringing", True, True))

            await ws.send_json({"type": "answer", "cameraEnabled": True, "videoCaps": browser_vcaps})
            st = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertTrue(st["camera"])
            self.assertEqual(st["videoSend"]["id"], 65537)
            self.assertEqual(st["videoSend"]["codec"], "h264")
            self.assertEqual(len(st["videoTracks"]), 1)
            self.assertEqual(st["videoTracks"][0]["id"], 65538)
            self.assertEqual(st["videoTracks"][0]["codec"], "jpeg")

            # call.ready carried video capabilities; call.answer carried cameraEnabled=True
            ready_cmd = next(c for c in self.sock.commands if c["type"] == "call.ready")
            self.assertEqual(ready_cmd["video"], browser_vcaps)
            ans_cmd = next(c for c in self.sock.commands if c["type"] == "call.answer")
            self.assertIs(ans_cmd["cameraEnabled"], True)

            # Both audio and video send tracks received track.start
            self.assertIn({"type": "track.start", "trackId": 1, "generation": 1}, self.media.sent_json)
            self.assertIn({"type": "track.start", "trackId": 65537, "generation": 1}, self.media.sent_json)

            # Browser -> daemon: WXV1 H.264 frame (keyframe + 90° CW rotation flag 0x05) becomes WXCM v3
            nal = b"\x00\x00\x00\x01\x65\x88\x84\x21"
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x05, 40_000, nal))
            await self._until(lambda: len(self.media.sent_bytes) >= 1)
            wxcm_tx = decode_wxcm_frame(self.media.sent_bytes[0])
            assert wxcm_tx is not None
            self.assertEqual(
                (wxcm_tx["kind"], wxcm_tx["flags"], wxcm_tx["trackId"], wxcm_tx["generation"], wxcm_tx["payload"]),
                (WXCM_KIND_H264, 0x05, 65537, 1, nal),
            )

            # Daemon -> browser: incoming WXCM video.frame relayed as WXV1 binary frame preserving rotation
            jpg = b"\xff\xd8\xff\xe0TEST\xff\xd9"
            self.media.queue.put_nowait({
                "type": "video.frame",
                "kind": WXCM_KIND_JPEG,
                "flags": 0x05,
                "trackId": 65538,
                "generation": 1,
                "sequence": 1,
                "timestampMicros": 66_000,
                "payload": jpg,
            })
            rx_raw = await self._next_bin(ws)
            rx_vid = decode_wxv1_frame(rx_raw)
            assert rx_vid is not None
            self.assertEqual(
                (rx_vid["id"], rx_vid["kind"], rx_vid["flags"], rx_vid["timestampMicros"], rx_vid["payload"]),
                (65538, WXCM_KIND_JPEG, 0x05, 66_000, jpg),
            )

            # Keyframe request: browser -> daemon, and daemon -> browser
            await ws.send_json({"type": "request_keyframe", "trackId": 65538})
            await self._until(lambda: any(m.get("type") == "video.request_keyframe" for m in self.media.sent_json))
            self.assertIn({"type": "video.request_keyframe", "trackId": 65538}, self.media.sent_json)

            self.media.queue.put_nowait({
                "type": "video.keyframe_requested", "callId": "vid-1", "trackId": 65537, "generation": 1,
            })
            kf = await self._next_json(ws, mtype="keyframe_requested")
            self.assertEqual(kf["generation"], 1)

            # Toggle camera off -> call.camera(enabled=False), video frames from page dropped
            await ws.send_json({"type": "camera", "enabled": False})
            st_off = await self._next_json(ws, pred=lambda m: m.get("camera") is False)
            self.assertFalse(st_off["camera"])
            self.assertEqual(self.sock.commands[-1], {"type": "call.camera", "callId": "vid-1", "enabled": False})
            tx_count = len(self.media.sent_bytes)
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x05, 80_000, nal))
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.media.sent_bytes), tx_count)

            # Re-enable camera + daemon advances video send generation -> sends track.start(gen=2)
            await ws.send_json({"type": "camera", "enabled": True})
            await self._next_json(ws, pred=lambda m: m.get("camera") is True)
            await self.b.handle_call_event({"type": "track.updated", "callId": "vid-1", "track": {
                "media": "video", "id": 65537, "generation": 2, "direction": "send", "active": True,
                "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
            }})
            self.assertIn({"type": "track.start", "trackId": 65537, "generation": 2}, self.media.sent_json)
            await ws.send_bytes(encode_wxv1_frame(2, WXCM_KIND_H264, 0x05, 120_000, nal))
            await self._until(lambda: len(self.media.sent_bytes) > tx_count)
            wxcm_tx2 = decode_wxcm_frame(self.media.sent_bytes[-1])
            assert wxcm_tx2 is not None
            self.assertEqual(wxcm_tx2["generation"], 2)
        finally:
            await ws.close()

    async def test_answer_video_call_with_camera_disabled_fallback(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": False,
                 "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
            ],
        }

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-nocam", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-nocam", "ownerToken": "own-nc"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-nocam", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": False,
                                "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"],
                                              "maxWidth": 640, "maxHeight": 480, "maxFps": 15}})
            st = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertFalse(st["camera"])
            ans_cmd = next(c for c in self.sock.commands if c["type"] == "call.answer")
            self.assertIs(ans_cmd["cameraEnabled"], False)
            # Audio send track started; inactive video send track NOT started
            self.assertIn({"type": "track.start", "trackId": 1, "generation": 1}, self.media.sent_json)
            self.assertNotIn({"type": "track.start", "trackId": 65537, "generation": 1}, self.media.sent_json)
        finally:
            await ws.close()

    async def test_conference_dynamic_video_tracks_and_participant_updates(self):
        room = "room@chatroom"
        self.daemon.add_group(room, "Team")
        self.daemon.group_members[room] = [
            {"id": "wxid_a", "displayName": "Alice"},
            {"id": "wxid_b", "displayName": "Bob"},
        ]
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": True,
                 "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "participantId": "wxid_a", "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
            ],
        }

        async def on_cmd(cmd):
            if cmd["type"] == "call.join":
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "conf-v", "revision": 2, "kind": "conference", "callType": "video",
                    "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                    "groupId": room, "participants": [
                        {"participantId": "p-a", "contactId": "wxid_a", "membership": "joined", "cameraEnabled": True},
                    ]}})
                return {"type": "command.result", "status": "accepted", "callId": "conf-v", "ownerToken": "own-cv"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [
            {"invitationId": "inv-v", "revision": 1, "groupId": room, "callerId": "wxid_a"}]})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            st0 = await self._next_json(ws)
            self.assertEqual((st0["phase"], st0["joinable"], st0["videoEnabled"]), ("invite", True, True))

            await ws.send_json({"type": "join", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"],
                                              "maxWidth": 640, "maxHeight": 480, "maxFps": 15}})
            st = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertTrue(st["camera"])
            join_cmd = next(c for c in self.sock.commands if c["type"] == "call.join")
            self.assertIs(join_cmd["cameraEnabled"], True)

            # Remote participant turns on video -> track.added on media socket updates videoTracks
            self.media.queue.put_nowait({
                "type": "track.added",
                "callId": "conf-v",
                "track": {
                    "media": "video", "id": 65539, "generation": 1, "direction": "receive",
                    "participantId": "p-a", "active": True,
                    "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                },
            })
            st_added = await self._next_json(ws, pred=lambda m: any(t["id"] == 65539 for t in m.get("videoTracks") or []))
            t_a = next(t for t in st_added["videoTracks"] if t["id"] == 65539)
            self.assertEqual(t_a["name"], "Alice")

            # Remote participant leaves -> track.removed drops track and sends video_drop
            self.media.queue.put_nowait({"type": "track.removed", "callId": "conf-v", "trackId": 65539})
            drop = await self._next_json(ws, mtype="video_drop")
            self.assertEqual(drop["trackId"], 65539)
        finally:
            await ws.close()

    async def test_dial_direct_video_via_call_and_vcall_removed(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        chat = await self.b.ensure_chat(self.daemon.threads["wxid_alice"])
        assert chat is not None

        # /call on v3 daemon with directVideo shows both voice and video buttons
        await self.b.on_tg_message(tg_event(chat, 20, "/call"))
        card = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(card), ["📞 语音呼叫", "📹 视频呼叫", "✖️ 取消"])
        video_url = _button_urls(card)[1]
        video_token = video_url.rsplit("/", 1)[1]

        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "out-vid-1", "revision": 2, "kind": "direct", "callType": cmd["callType"],
                        "direction": "outgoing", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "out-vid-1", "ownerToken": "own-ov"}
            return None

        self.sock.on_command = on_cmd
        ws = await self._page(video_token)
        try:
            st0 = await self._next_json(ws)
            self.assertEqual((st0["phase"], st0["dialable"], st0["videoCall"]), ("dial", True, True))
            await ws.send_json({"type": "dial", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"],
                                              "maxWidth": 640, "maxHeight": 480, "maxFps": 15}})
            st = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertTrue(st["videoCall"])
            dial_cmd = next(c for c in self.sock.commands if c["type"] == "call.dial")
            self.assertEqual(dial_cmd["callType"], "video")
            self.assertIs(dial_cmd["cameraEnabled"], True)
            self.assertIn("📹 <b>微信视频通话</b>", card.text)
        finally:
            await ws.close()

        # /vcall is no longer a bridge command (no dial card or request created)
        bot_sent_before = len(self.b.bot.sent)
        await self.b.on_tg_message(tg_event(chat, 21, "/vcall"))
        self.assertEqual(len(self.b.bot.sent), bot_sent_before)
        self.assertEqual(self.b._dial_requests, {})

        # /call when directVideo capability is absent shows only the single voice button
        self.b._calls_caps["directVideo"] = False
        await self.b.on_tg_message(tg_event(chat, 22, "/call"))
        acard = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(acard), ["📞 开始呼叫", "✖️ 取消"])

    async def _press(self, msg, label: str, user: int = 999):
        from tests.fakes import _CallbackEvent

        data = next(
            d for row in msg.kwargs["buttons"] for b in row
            if label in b.text
            and (d := getattr(getattr(b, "type", None), "data", None) or getattr(b, "data", None))
        )
        ev = _CallbackEvent(user, data)
        await self.b.on_bot_callback(ev)
        return ev

    async def test_group_call_video_and_call_invite_video_title_and_control_events(self):
        room = "vroom@chatroom"
        self.daemon.add_group(room, "VideoTeam")
        self.daemon.group_members[room] = [
            {"id": "wxid_a", "displayName": "Alice"},
            {"id": "wxid_b", "displayName": "Bob"},
        ]
        chat = await self.b.ensure_chat(self.daemon.threads[room])
        assert chat is not None

        # /call in a group opens the group picker and offers both voice and video buttons once selected
        await self.b.on_tg_message(tg_event(chat, 30, "/call"))
        picker = self.b.bot.sent[-1]
        self.assertIn("📞 <b>微信群语音通话</b>", picker.text)

        # Select Alice by pressing the real Telegram inline button
        req = next(iter(self.b._dial_requests.values()))
        await self._press(picker, "Alice")
        self.assertIn("📞 语音呼叫（1 人）", _button_texts(picker))
        self.assertIn("📹 视频呼叫（1 人）", _button_texts(picker))

        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "gvid-1", "revision": 2, "kind": "conference", "callType": "video",
                        "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                        "groupId": room, "participants": [
                            {"participantId": "p-a", "contactId": "wxid_a", "membership": "joined", "cameraEnabled": True},
                        ]}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "gvid-1", "ownerToken": "own-gv"}
            return None

        self.sock.on_command = on_cmd
        vtoken = self.b.web_app.token_for_dial(req, video=True)
        ws = await self._page(vtoken)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "dial", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"],
                                              "maxWidth": 640, "maxHeight": 480, "maxFps": 15}})
            st = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertTrue(st["group"])
            self.assertTrue(st["videoCall"])

            # Inviting more members into an active group VIDEO call uses the video invite title
            await self._press(picker, "邀请更多人")
            inv_msg = self.b.bot.sent[-1]
            self.assertIn("➕ <b>邀请加入群视频通话</b>", inv_msg.text)

            # call.control (upstream CallControl schema) updates remoteCamera; participant.updated updates camera state
            await self.b.handle_call_event({
                "type": "call.control", "callId": "gvid-1", "participantId": "wxid_a",
                "control": {"kind": "camera", "enabled": False},
            })
            st_ctrl = await self._next_json(ws, pred=lambda m: m.get("remoteCamera") is False)
            self.assertIs(st_ctrl["remoteCamera"], False)

            await self.b.handle_call_event({
                "type": "participant.updated", "callId": "gvid-1",
                "participant": {"participantId": "p-a", "contactId": "wxid_a", "membership": "joined",
                                "cameraEnabled": False, "microphoneEnabled": True},
            })
            st_part = await self._next_json(
                ws, pred=lambda m: any(p.get("camera") is False for p in m.get("participants") or []),
            )
            self.assertEqual(st_part["participants"][0]["name"], "Alice")
            self.assertIs(st_part["participants"][0]["camera"], False)
            self.assertIs(st_part["participants"][0]["muted"], False)
        finally:
            await ws.close()

    async def test_audio_only_capabilities_omit_video_fields_and_v2_handshake_rejected(self):
        from aiohttp import web
        from bridge.wechat import WeChatClient, WeChatError

        self.daemon.add_thread("wxid_alice", "Alice")
        chat = await self.b.ensure_chat(self.daemon.threads["wxid_alice"])
        assert chat is not None
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-audio-only", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "conferenceCreate": True, "conferenceJoin": True, "conferenceAudio": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
        })
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
            "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                               "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
        }
        # Audio-only capabilities on /call show a single voice button and omit video fields
        await self.b.on_tg_message(tg_event(chat, 40, "/call"))
        card = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(card), ["📞 开始呼叫", "✖️ 取消"])
        token = _button_urls(card)[0].rsplit("/", 1)[1]

        async def on_cmd(cmd):
            if cmd["type"] == "call.dial":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "ao-dial", "revision": 2, "kind": "direct", "callType": "voice",
                        "direction": "outgoing", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "ao-dial", "ownerToken": "own-ao"}
            return None

        self.sock.on_command = on_cmd
        ws = await self._page(token, video_caps={"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"]})
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "dial", "cameraEnabled": False,
                                "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"]}})
            await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            ready_cmd = next(c for c in self.sock.commands if c["type"] == "call.ready")
            dial_cmd = next(c for c in self.sock.commands if c["type"] == "call.dial")
            self.assertNotIn("video", ready_cmd)
            self.assertNotIn("cameraEnabled", dial_cmd)
        finally:
            await ws.close()

        # Legacy Calls Protocol v2 control socket is rejected cleanly
        async def v2_control(request):
            cws = web.WebSocketResponse()
            await cws.prepare(request)
            hello_req = await cws.receive_json()
            self.assertEqual(hello_req["supportedProtocolVersions"], [3, 4])
            await cws.send_json({"type": "hello", "protocolVersion": 2, "clientId": "ctl-v2"})
            await cws.close()
            return cws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/socket", v2_control)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        wx = WeChatClient(f"http://127.0.0.1:{runner.addresses[0][1]}", "tok", "acc1")
        try:
            with self.assertRaises(WeChatError) as cm:
                await wx.calls_socket()
            self.assertEqual(cm.exception.code, "unsupported_protocol_version")
        finally:
            await wx.close()
            await runner.cleanup()

    async def test_attach_device_switch_honors_camera_denied_fallback(self):
        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-sw", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-sw", "ownerToken": "own-sw"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-sw", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws1 = await self._page(token)
        ws2 = await self._page(token)
        try:
            await self._next_json(ws1)
            await self._next_json(ws2)
            await ws1.send_json({"type": "answer", "cameraEnabled": True,
                                 "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"]}})
            st1 = await self._next_json(ws1, pred=lambda m: m.get("phase") == "active")
            self.assertTrue(st1["mine"] and st1["camera"])

            # Device B attaches with camera denied (cameraEnabled=False) -> daemon receives call.camera(False)
            await ws2.send_json({"type": "attach", "cameraEnabled": False})
            st2 = await self._next_json(ws2, pred=lambda m: m.get("mine") is True and m.get("camera") is False)
            self.assertFalse(st2["camera"])
            self.assertIn({"type": "call.camera", "callId": "vid-sw", "enabled": False}, self.sock.commands)
        finally:
            await ws1.close()
            await ws2.close()

    async def test_video_page_serves_stage_pip_and_wxv1_media_engine(self):
        async with self.http.get(self.base + "/call/sometoken") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("speaker-selection=(self)", r.headers.get("Permissions-Policy", ""))
            body = await r.text()
        for marker in (
            'id="stage"',
            'id="pip"',
            'id="selfVideo"',
            'avc1.42001e',
            'parseH264SpsCodec',
            'pickH264Codec',
            'image/jpeg',
            'request_keyframe',
            '摄像头已开',
            '摄像头已关',
            '麦克风已开',
            '扬声器已开',
            '扬声器已关',
            '翻转镜头',
            '对方已关闭摄像头',
            "$('pip').onclick = flipCamera",
            'wsOpen',
            'main.video-live .hint{position:fixed',
            '.pip video{width:100%;height:100%;object-fit:contain',
            'syncPipLayout',
        ):
            self.assertIn(marker, body)
        self.assertNotIn('.pip video{width:100%;height:100%;object-fit:cover', body)
        # Disconnected WS must not duplicate status+hint text
        self.assertNotIn("hint('连接已断开，正在重连…'", body)
        # iOS Safari requires startAudio() (AudioContext creation) synchronously before awaiting videoCapsReady
        wm = body[body.index("async function withMedia"):body.index("async function toggleCamera")]
        self.assertLess(wm.index("startAudio("), wm.index("await videoCapsReady"))
        # flipCamera() flushes queued outgoing video via clear_video (v4+) without toggling camera off
        fc = body[body.index("async function flipCamera"):body.index("let pipDrag")]
        self.assertIn("clear_video", fc)

    async def test_video_backpressure_drops_pframes_and_recovers_on_keyframe(self):
        from bridge.webapp import VIDEO_WS_MAX_BUFFER, decode_wxv1_frame, encode_wxv1_frame

        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-bp", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-bp", "ownerToken": "own-bp"}
            return None

        self.sock.on_command = on_cmd
        self.ready_payload["receiveTracks"][1]["format"]["codec"] = "h264"
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-bp", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"]}})
            await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            sess = self.b.web_app.sessions["vid-bp"]
            assert sess.active_ws is not None

            # Simulate browser socket write buffer congestion (> VIDEO_WS_MAX_BUFFER)
            fake_buf = VIDEO_WS_MAX_BUFFER + 1024
            orig_req = sess.active_ws._req
            sess.active_ws._req = SimpleNamespace(
                transport=SimpleNamespace(get_write_buffer_size=lambda: fake_buf)
            )
            try:
                # Congested H.264 frame is dropped AND triggers video.request_keyframe
                self.media.queue.put_nowait({
                    "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x04,  # P-frame
                    "trackId": 65538, "generation": 1, "sequence": 1, "timestampMicros": 20_000,
                    "payload": b"\x00\x00\x00\x01\x41drop",
                })
                await self._until(lambda: any(m.get("type") == "video.request_keyframe" for m in self.media.sent_json))

                # Buffer drains, but delta P-frame is STILL dropped until an IDR keyframe arrives
                fake_buf = 0
                self.media.queue.put_nowait({
                    "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x04,  # delta P-frame
                    "trackId": 65538, "generation": 1, "sequence": 2, "timestampMicros": 40_000,
                    "payload": b"\x00\x00\x00\x01\x41stale_p",
                })
                self.media.queue.put_nowait({
                    "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x05,  # IDR keyframe + rot 90
                    "trackId": 65538, "generation": 1, "sequence": 3, "timestampMicros": 60_000,
                    "payload": b"\x00\x00\x00\x01\x65clean_idr",
                })
                rx = decode_wxv1_frame(await self._next_bin(ws))
                assert rx is not None
                self.assertEqual(rx["payload"], b"\x00\x00\x00\x01\x65clean_idr")
            finally:
                sess.active_ws._req = orig_req

            # Uplink daemon media socket backpressure drops video frame and pushes keyframe_requested to browser
            self.media.write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 3
            tx_before = len(self.media.sent_bytes)
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 100_000, b"\x00\x00\x00\x01\x41up"))
            kf_msg = await self._next_json(ws, mtype="keyframe_requested")
            self.assertEqual(kf_msg["trackId"], 65537)
            self.assertEqual(len(self.media.sent_bytes), tx_before)
            # On v3 control socket, congestion must never send call.clear_video
            self.assertFalse(any(c.get("type") == "call.clear_video" for c in self.sock.commands))

            # After write buffer drains, post-congestion delta P-frame is STILL dropped until an IDR keyframe arrives
            self.media.write_buffer_size = lambda: 0
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 120_000, b"\x00\x00\x00\x01\x41trunc_p"))
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x05, 140_000, b"\x00\x00\x00\x01\x65clean_up"))
            await self._until(lambda: len(self.media.sent_bytes) == tx_before + 1)
            up_kf = decode_wxcm_frame(self.media.sent_bytes[-1])
            assert up_kf is not None
            self.assertEqual(up_kf["payload"], b"\x00\x00\x00\x01\x65clean_up")
            # Subsequent P-frame after the clean keyframe flows normally
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 160_000, b"\x00\x00\x00\x01\x41next_p"))
            await self._until(lambda: len(self.media.sent_bytes) == tx_before + 2)
            up_p = decode_wxcm_frame(self.media.sent_bytes[-1])
            assert up_p is not None
            self.assertEqual(up_p["payload"], b"\x00\x00\x00\x01\x41next_p")
        finally:
            await ws.close()

    async def test_clear_video_v4_advances_generation_and_restarts_video_send_track(self):
        from bridge.webapp import encode_wxv1_frame

        self.daemon.add_thread("wxid_alice", "Alice")
        self.sock.protocol_version = 4
        self.ready_payload["protocolVersion"] = 4

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-clr-v4", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-clr-v4", "ownerToken": "own-cv4"}
            if cmd["type"] == "call.clear_video":
                async def advance_gen():
                    await asyncio.sleep(0.01)
                    self.media.queue.put_nowait({
                        "type": "track.updated",
                        "callId": "vid-clr-v4",
                        "track": {
                            "media": "video", "id": 65537, "generation": 2, "direction": "send", "active": True,
                            "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480,
                                       "maxFps": 15, "bitrateKbps": 600},
                        },
                    })
                    self.media.queue.put_nowait({
                        "type": "video.keyframe_requested", "trackId": 65537, "generation": 2,
                    })
                asyncio.create_task(advance_gen())
                return {"type": "command.result", "status": "accepted"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-clr-v4", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["jpeg"]}})
            st0 = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            self.assertEqual(st0["videoSend"]["generation"], 1)

            # Page flips camera -> sends clear_video -> daemon receives call.clear_video, advances gen to 2
            await ws.send_json({"type": "clear_video"})
            st2 = await self._next_json(
                ws, pred=lambda m: (m.get("videoSend") or {}).get("generation") == 2,
            )
            self.assertEqual(st2["videoSend"]["generation"], 2)
            self.assertIn({"type": "call.clear_video", "callId": "vid-clr-v4"}, self.sock.commands)
            self.assertIn({"type": "track.start", "trackId": 65537, "generation": 2}, self.media.sent_json)

            # Stale gen-1 frame is dropped while gen-2 keyframe is forwarded with WXCM v3 header
            before = len(self.media.sent_bytes)
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x01, 10_000, b"\x00\x00\x00\x01\x65old"))
            await ws.send_bytes(encode_wxv1_frame(2, WXCM_KIND_H264, 0x05, 20_000, b"\x00\x00\x00\x01\x65new"))
            await self._until(lambda: len(self.media.sent_bytes) == before + 1)
            raw = self.media.sent_bytes[-1]
            self.assertEqual(raw[4], 3)  # WXCM binary version stays 3
            parsed = decode_wxcm_frame(raw)
            assert parsed is not None
            self.assertEqual(parsed["generation"], 2)
            self.assertEqual(parsed["sequence"], 1)
            self.assertEqual(parsed["payload"], b"\x00\x00\x00\x01\x65new")
        finally:
            await ws.close()

    async def test_clear_video_on_v3_socket_never_sends_command_and_falls_back_to_keyframe(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.sock.protocol_version = 3

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-clr-v3", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-clr-v3", "ownerToken": "own-cv3"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-clr-v3", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["jpeg"]}})
            await self._next_json(ws, pred=lambda m: m.get("phase") == "active")

            await ws.send_json({"type": "clear_video"})
            kf_msg = await self._next_json(ws, mtype="keyframe_requested")
            self.assertEqual(kf_msg["trackId"], 65537)
            self.assertEqual(kf_msg["generation"], 1)
            # Must NEVER send call.clear_video on a v3 control socket (would drop /calls/socket)
            self.assertFalse(any(c.get("type") == "call.clear_video" for c in self.sock.commands))
        finally:
            await ws.close()

    async def test_uplink_video_congestion_triggers_throttled_clear_video_on_v4_only(self):
        from bridge.webapp import VIDEO_WS_MAX_BUFFER, encode_wxv1_frame

        self.daemon.add_thread("wxid_alice", "Alice")
        self.sock.protocol_version = 4
        self.ready_payload["protocolVersion"] = 4

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-cong-v4", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-cong-v4", "ownerToken": "own-cg4"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-cong-v4", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": True,
                                "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["jpeg"]}})
            await self._next_json(ws, pred=lambda m: m.get("phase") == "active")

            self.media.write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 3
            tx_before = len(self.media.sent_bytes)
            # First congested H.264 frame drops, pushes keyframe_requested, and spawns call.clear_video
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 100_000, b"\x00\x00\x00\x01\x41up1"))
            kf_msg = await self._next_json(ws, mtype="keyframe_requested")
            self.assertEqual(kf_msg["trackId"], 65537)
            await self._until(lambda: any(c.get("type") == "call.clear_video" for c in self.sock.commands))
            self.assertEqual(len(self.media.sent_bytes), tx_before)

            # Immediate subsequent congested frames within KEYFRAME_REQ_COOLDOWN must NOT spam call.clear_video
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 120_000, b"\x00\x00\x00\x01\x41up2"))
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_JPEG, 0x01, 140_000, b"\xff\xd8\xff\xd9"))
            await asyncio.sleep(0.05)
            clears = [c for c in self.sock.commands if c.get("type") == "call.clear_video"]
            self.assertEqual(clears, [{"type": "call.clear_video", "callId": "vid-cong-v4"}])

            # After buffer recovers, delta P-frame stays dropped until an H.264 keyframe arrives
            self.media.write_buffer_size = lambda: 0
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 160_000, b"\x00\x00\x00\x01\x41stale_p"))
            await ws.send_bytes(encode_wxv1_frame(1, WXCM_KIND_H264, 0x05, 180_000, b"\x00\x00\x00\x01\x65fresh_idr"))
            await self._until(lambda: len(self.media.sent_bytes) == tx_before + 1)
            parsed = decode_wxcm_frame(self.media.sent_bytes[-1])
            assert parsed is not None
            self.assertEqual(parsed["payload"], b"\x00\x00\x00\x01\x65fresh_idr")

            # Detached /media must refuse call.clear_video
            sess = self.b.web_app.sessions["vid-cong-v4"]
            orig_media = sess.media
            sess.media = None
            try:
                self.assertFalse(await self.b.web_app.clear_video(sess))
            finally:
                sess.media = orig_media
        finally:
            await ws.close()

    async def test_no_video_from_wechat_logs_receive_codec_and_nudges_keyframe(self):
        from unittest import mock

        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-nov", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-nov", "ownerToken": "own-nov"}
            return None

        self.sock.on_command = on_cmd
        self.ready_payload["receiveTracks"][1]["format"].update(codec="jpeg", mode="transcoded")
        with mock.patch("bridge.webapp.calls.AUDIO_CHECK_SECONDS", 0.05), \
                self.assertLogs("bridge.webapp", level="INFO") as logs:
            await self.b.handle_call_event({"type": "call.offered", "offer": {
                "callId": "vid-nov", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
            token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
            ws = await self._page(token)
            try:
                await self._next_json(ws)
                await ws.send_json({"type": "answer", "cameraEnabled": True,
                                    "videoCaps": {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"]}})
                await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
                await self._until(lambda: any(m.get("type") == "video.request_keyframe" and m.get("trackId") == 65538
                                              for m in self.media.sent_json))
            finally:
                await ws.close()
        out = "\n".join(logs.output)
        self.assertIn("video receive 65538 jpeg/transcoded", out)
        self.assertIn("no video from WeChat", out)
        self.assertIn("WX_CALL_VIDEO_TRACE=1", out)

    async def test_remote_muted_late_participant_name_refresh_and_video_invite_titles(self):
        room = "joinroom@chatroom"
        self.daemon.add_group(room, "JoinTeam")
        self.daemon.group_members[room] = [
            {"id": "wxid_a", "displayName": "Alice"},
            {"id": "wxid_b", "displayName": "Bob"},
        ]
        self.daemon.add_contact("wxid_b", "Bob", remark="老鲍", nickname="Bob")
        self.b._self_wxid = "wxid_me"

        # 1) Explicit video/voice conference invitations use exact titles; unspecified invite uses generic group call title
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [
            {"invitationId": "inv-voice", "revision": 1, "groupId": room, "callerId": "wxid_a", "callType": "voice"},
            {"invitationId": "inv-unspecified", "revision": 1, "groupId": room, "callerId": "wxid_a"},
        ]})
        self.assertIn("📞 <b>微信群语音通话邀请</b>", self.b.bot.sent[-2].text)
        self.assertIn("📞 <b>微信群通话邀请</b>", self.b.bot.sent[-1].text)
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [
            {"invitationId": "inv-vid", "revision": 1, "groupId": room, "callerId": "wxid_a", "callType": "video"},
        ]})
        inv_card = self.b.bot.sent[-1]
        self.assertIn("📹 <b>微信群视频通话邀请</b>", inv_card.text)

        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
            ],
            "receiveTracks": [
                # Arrives with opaque participantId "p-b" BEFORE call.state / participant.updated maps p-b -> wxid_b!
                {"media": "video", "id": 65540, "generation": 1, "direction": "receive",
                 "participantId": "p-b", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
        }

        async def on_cmd(cmd):
            if cmd["type"] == "call.join":
                async def delayed_state():
                    await asyncio.sleep(0.02)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "conf-late", "revision": 2, "kind": "conference", "callType": "video",
                        "direction": "outgoing", "state": "connected", "ownedByThisClient": True,
                        "groupId": room, "participants": [
                            {"participantId": "p-me", "contactId": "wxid_me", "membership": "joined"},
                            {"participantId": "p-b", "contactId": "wxid_b", "membership": "joined",
                             "cameraEnabled": True, "microphoneEnabled": True},
                        ]}})
                asyncio.create_task(delayed_state())
                return {"type": "command.result", "status": "accepted", "callId": "conf-late", "ownerToken": "own-l"}
            return None

        self.sock.on_command = on_cmd
        token = _button_urls(inv_card)[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "join", "cameraEnabled": False})
            # Once call.state arrives, both videoTracks[0].name and participants resolve p-b -> wxid_b -> remark "老鲍"
            st = await self._next_json(
                ws,
                pred=lambda m: m.get("phase") == "active"
                and any(t.get("name") == "老鲍" for t in m.get("videoTracks") or []),
            )
            bob_part = next(p for p in st["participants"] if p["contactId"] == "wxid_b")
            me_part = next(p for p in st["participants"] if p["contactId"] == "wxid_me")
            self.assertEqual(bob_part["name"], "老鲍")
            self.assertFalse(bob_part["self"])
            self.assertTrue(me_part["self"])

            # Self microphone control is ignored for remoteMuted; remote participant mute updates remoteMuted & participant
            await self.b.handle_call_event({
                "type": "call.control", "callId": "conf-late", "participantId": "wxid_me",
                "control": {"kind": "microphone", "muted": True},
            })
            self.assertIsNone(self.b._active_calls["conf-late"].get("remote_muted"))

            await self.b.handle_call_event({
                "type": "call.control", "callId": "conf-late", "participantId": "p-b",
                "control": {"kind": "microphone", "muted": True},
            })
            st_m = await self._next_json(ws, pred=lambda m: m.get("remoteMuted") is True)
            bob_after = next(p for p in st_m["participants"] if p["contactId"] == "wxid_b")
            self.assertIs(bob_after["muted"], True)

            # Attaching a second browser socket requests an IDR keyframe for the active H.264 receive track
            self.media.sent_json.clear()
            ws2 = await self._page(token)
            try:
                await self._next_json(ws2)
                await ws2.send_json({"type": "attach"})
                await self._next_json(ws2, pred=lambda m: m.get("mine") is True)
                self.assertIn({"type": "video.request_keyframe", "trackId": 65540}, self.media.sent_json)
            finally:
                await ws2.close()
        finally:
            await ws.close()

    async def test_answer_video_offer_race_resends_ready_video_caps_and_requests_initial_h264_keyframe(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.ready_payload["receiveTracks"][1]["format"]["codec"] = "h264"

        async def on_cmd(cmd):
            if cmd["type"] == "call.ready" and cmd.get("scope", {}).get("kind") == "offer":
                # Offer transitioned pending -> offered (and upgraded callType to video) right before call.ready arrived
                await self.b.handle_call_event({"type": "call.offered", "offer": {
                    "callId": "vid-race", "revision": 2, "kind": "direct", "callType": "video",
                    "callerId": "wxid_alice"}})
                return {"type": "command.result", "status": "error", "code": "offer_expired"}
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-race", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-race", "ownerToken": "own-vr"}
            return None

        self.sock.on_command = on_cmd
        # Initial pending offer omitted callType (defaults to voice), then call.offered upgrades to video
        await self.b.handle_call_event({"type": "call.pending", "offer": {
            "callId": "vid-race", "revision": 1, "kind": "direct", "callerId": "wxid_alice"}})
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-race", "revision": 1, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        # Force stage back to pending to simulate the in-flightpending->offered race inside answer()
        self.b._active_calls["vid-race"]["stage"] = "pending"

        token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ios_vcaps = {
            "sendCodecs": ["h264", "jpeg"],
            "receiveCodecs": ["jpeg"],
            "maxWidth": 640, "maxHeight": 480, "maxFps": 15,
        }
        ws = await self._page(token, video_caps=ios_vcaps)
        try:
            st0 = await self._next_json(ws)
            self.assertTrue(st0["videoCall"])
            await ws.send_json({"type": "answer", "cameraEnabled": True, "videoCaps": ios_vcaps})
            await self._next_json(ws, pred=lambda m: m.get("phase") == "active")

            # After offer-scoped call.ready failed with offer_expired, answer() must still register videoCaps via kind='all'
            all_ready = [
                c for c in self.sock.commands
                if c["type"] == "call.ready" and c.get("ready") and c.get("scope", {}).get("kind") == "all"
            ]
            self.assertEqual(len(all_ready), 1)
            self.assertEqual(all_ready[0]["video"], ios_vcaps)

            # If no initial keyframe arrives promptly on /media attach (or an orphan P-frame arrives first),
            # CallSession automatically requests an IDR keyframe for the H.264 receive track
            await self._until(lambda: {"type": "video.request_keyframe", "trackId": 65538} in self.media.sent_json)

            # Dynamically added H.264 receive track that sends an orphan P-frame before IDR immediately requests keyframe
            self.media.sent_json.clear()
            self.media.queue.put_nowait({
                "type": "track.added",
                "callId": "vid-race",
                "track": {
                    "media": "video", "id": 65541, "generation": 1, "direction": "receive",
                    "participantId": "wxid_alice", "active": True,
                    "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                },
            })
            self.media.queue.put_nowait({
                "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x04,  # orphan P-frame before any IDR
                "trackId": 65541, "generation": 1, "sequence": 1, "timestampMicros": 20_000,
                "payload": b"\x00\x00\x00\x01\x41orphan_p",
            })
            await self._until(lambda: {"type": "video.request_keyframe", "trackId": 65541} in self.media.sent_json)
        finally:
            await ws.close()

    async def test_call_watch_visibility_detach_reattach_and_per_track_on_v360(self):
        from unittest import mock
        from bridge.webapp import calls as web_calls
        from bridge.webapp import decode_wxv1_frame

        self.daemon.add_thread("wxid_alice", "Alice")
        self.ready_payload["receiveTracks"][1]["format"]["codec"] = "h264"

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-watch", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-watch", "ownerToken": "own-w"}
            return None

        self.sock.on_command = on_cmd
        with mock.patch.object(web_calls, "AUDIO_CHECK_SECONDS", 0.08), \
                self.assertLogs("bridge.webapp", level="INFO") as logs:
            await self.b.handle_call_event({"type": "call.offered", "offer": {
                "callId": "vid-watch", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
            token = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
            ws1 = await self._page(token)
            ws2 = await self._page(token)
            try:
                await self._next_json(ws1)
                await self._next_json(ws2)
                await ws1.send_json({"type": "answer", "cameraEnabled": True, "visible": True,
                                     "videoCaps": {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"]}})
                st = await self._next_json(ws1, pred=lambda m: m.get("phase") == "active")
                self.assertTrue(st["watching"])
                self.assertTrue(st["videoTracks"][0]["watching"])
                # Watching defaults to True on connect: no redundant call.watch sent initially
                self.assertEqual([c for c in self.sock.commands if c["type"] == "call.watch"], [])

                # Passive non-owning tab ws2 going hidden must NOT pause video for active ws1
                await ws2.send_json({"type": "watch", "enabled": False, "visibility": True})
                await asyncio.sleep(0.02)
                self.assertEqual([c for c in self.sock.commands if c["type"] == "call.watch"], [])

                # Active tab ws1 goes to background -> call.watch(enabled=False) sent; in-flight frames dropped
                await ws1.send_json({"type": "watch", "enabled": False, "visibility": True})
                st_off = await self._next_json(ws1, pred=lambda m: m.get("watching") is False)
                self.assertFalse(st_off["videoTracks"][0]["watching"])
                watch_cmds = [c for c in self.sock.commands if c["type"] == "call.watch"]
                self.assertEqual(watch_cmds, [{"type": "call.watch", "callId": "vid-watch", "enabled": False}])

                self.media.sent_json.clear()
                self.media.queue.put_nowait({
                    "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x04,
                    "trackId": 65538, "generation": 1, "sequence": 1, "timestampMicros": 20_000,
                    "payload": b"\x00\x00\x00\x01\x41inflight_p",
                })
                await asyncio.sleep(0.1)
                # No keyframe request while unwatched, and no false-positive "no video from WeChat" warning
                self.assertNotIn({"type": "video.request_keyframe", "trackId": 65538}, self.media.sent_json)
                self.assertFalse(any("no video from WeChat" in m for m in logs.output), logs.output)

                # Foregrounding ws1 -> call.watch(enabled=True) sent; IDR keyframe resumes video cleanly
                await ws1.send_json({"type": "watch", "enabled": True, "visibility": True})
                st_on = await self._next_json(ws1, pred=lambda m: m.get("watching") is True)
                self.assertTrue(st_on["videoTracks"][0]["watching"])
                watch_cmds = [c for c in self.sock.commands if c["type"] == "call.watch"]
                self.assertEqual(watch_cmds[-1], {"type": "call.watch", "callId": "vid-watch", "enabled": True})

                self.media.queue.put_nowait({
                    "type": "video.frame", "kind": WXCM_KIND_H264, "flags": 0x05,
                    "trackId": 65538, "generation": 1, "sequence": 2, "timestampMicros": 40_000,
                    "payload": b"\x00\x00\x00\x01\x65resumed_idr",
                })
                rx = decode_wxv1_frame(await self._next_bin(ws1))
                assert rx is not None
                self.assertEqual(rx["payload"], b"\x00\x00\x00\x01\x65resumed_idr")

                # Per-track watch toggle forwards trackId to agent-wechat
                await ws1.send_json({"type": "watch", "enabled": False, "trackId": 65538})
                st_tr_off = await self._next_json(
                    ws1, pred=lambda m: any(t.get("watching") is False for t in m.get("videoTracks") or []),
                )
                self.assertTrue(st_tr_off["watching"])
                self.assertEqual(
                    self.sock.commands[-1],
                    {"type": "call.watch", "callId": "vid-watch", "enabled": False, "trackId": 65538},
                )
                await ws1.send_json({"type": "watch", "enabled": True, "trackId": 65538})
                await self._next_json(
                    ws1, pred=lambda m: all(t.get("watching") is True for t in m.get("videoTracks") or []),
                )
                self.assertEqual(
                    self.sock.commands[-1],
                    {"type": "call.watch", "callId": "vid-watch", "enabled": True, "trackId": 65538},
                )

                # Detaching ws1 during the 20 s grace window pauses watching; ws2 attaching resumes watching
                await ws1.close()
                await self._until(
                    lambda: self.sock.commands[-1] == {"type": "call.watch", "callId": "vid-watch", "enabled": False},
                )
                await ws2.send_json({"type": "attach", "visible": True})
                st2 = await self._next_json(ws2, pred=lambda m: m.get("mine") is True and m.get("watching") is True)
                self.assertTrue(st2["watching"])
                self.assertEqual(
                    self.sock.commands[-1], {"type": "call.watch", "callId": "vid-watch", "enabled": True},
                )
            finally:
                await ws1.close()
                await ws2.close()

    async def test_call_watch_omitted_on_voice_only_calls(self):
        # A pure voice call without video receive tracks never sends call.watch
        self.daemon.add_thread("wxid_alice", "Alice")
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 3,
            "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
            "receiveTracks": [{"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                               "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
        }

        async def on_voice_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "voice-360", "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "voice-360", "ownerToken": "own-v36"}
            return None

        self.sock.on_command = on_voice_cmd
        self.sock.commands.clear()
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "voice-360", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        vtok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        vws = await self._page(vtok)
        try:
            await self._next_json(vws)
            await vws.send_json({"type": "answer", "visible": False})
            await self._next_json(vws, pred=lambda m: m.get("phase") == "active")
            await vws.send_json({"type": "watch", "enabled": True, "visibility": True})
            await asyncio.sleep(0.03)
            self.assertEqual([c for c in self.sock.commands if c["type"] == "call.watch"], [])
        finally:
            await vws.close()

    async def test_direct_hd_video_negotiation_passthrough_bitrate_conference_sd_and_buffer(self):
        from bridge.webapp import VIDEO_WS_MAX_BUFFER, encode_wxv1_frame
        from bridge.webapp.calls import _sanitize_video_caps

        self.daemon.add_thread("wxid_alice", "Alice")
        # 1) Sanitization rules: HD allowed only with H.264 send + both dims + HD host ceiling + direct call
        host_hd = {"sendCodecs": ["h265", "h264", "jpeg"], "receiveCodecs": ["h265", "h264", "jpeg"],
                   "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        host_sd = {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"],
                   "maxWidth": 640, "maxHeight": 480, "maxFps": 15}
        browser_hd = {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"],
                      "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        self.assertEqual(
            _sanitize_video_caps(browser_hd, host_caps=host_hd, allow_hd=True),
            {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"],
             "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15},
        )
        # Legacy SD daemon clamps browser HD down to 640x480
        self.assertEqual(
            _sanitize_video_caps(browser_hd, host_caps=host_sd, allow_hd=True)["maxWidth"], 640,
        )
        self.assertEqual(
            _sanitize_video_caps(browser_hd, host_caps=host_sd, allow_hd=True)["maxHeight"], 480,
        )
        # Conference call stays capped at SD even on an HD daemon
        conf_caps = _sanitize_video_caps(browser_hd, host_caps=host_hd, allow_hd=False)
        self.assertEqual((conf_caps["maxWidth"], conf_caps["maxHeight"]), (640, 480))
        # JPEG-only browser stays capped at SD
        jpeg_caps = _sanitize_video_caps(
            {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"], "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15},
            host_caps=host_hd, allow_hd=True,
        )
        self.assertEqual((jpeg_caps["maxWidth"], jpeg_caps["maxHeight"]), (640, 480))
        # Partial dimensions (missing maxHeight) fall back to SD ceilings
        partial_caps = _sanitize_video_caps(
            {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h264", "jpeg"], "maxWidth": 1920, "maxFps": 15},
            host_caps=host_hd, allow_hd=True,
        )
        self.assertEqual((partial_caps["maxWidth"], partial_caps["maxHeight"]), (640, 480))

        # 2) End-to-end direct HD video answer with passthrough bitrate derivation & HD uplink buffer
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 4, "clientId": "ctl-hd", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "directVideo": True,
                "conferenceCreate": True, "conferenceJoin": True, "conferenceInvite": True,
                "conferenceAudio": True, "conferenceVideo": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "videoCapabilities": host_hd,
        })
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 4,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65538, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
        }

        async def on_hd_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-hd-1", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-hd-1", "ownerToken": "own-hd1"}
            return None

        self.sock.on_command = on_hd_cmd
        self.sock.commands.clear()
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-hd-1", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        tok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(tok, video_caps=browser_hd)
        try:
            st0 = await self._next_json(ws)
            self.assertEqual((st0.get("videoMaxWidth"), st0.get("videoMaxHeight")), (1920, 1080))
            await ws.send_json({"type": "answer", "cameraEnabled": True, "videoCaps": browser_hd})
            st_active = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            ready_cmds = [c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready")]
            self.assertTrue(ready_cmds)
            self.assertEqual((ready_cmds[-1]["video"]["maxWidth"], ready_cmds[-1]["video"]["maxHeight"]), (1920, 1080))
            vsend = st_active["videoSend"]
            self.assertEqual((vsend["maxWidth"], vsend["maxHeight"]), (1920, 1080))
            self.assertEqual(vsend["bitrateKbps"], 3375)

            # HD uplink allows buffer bursts above SD's 2x limit (e.g. 3x = 192 KiB) without dropping
            self.media.write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 3
            tx_before = len(self.media.sent_bytes)
            kf = encode_wxv1_frame(1, WXCM_KIND_H264, 0x05, 1000, b"\x00\x00\x00\x01\x65\x88")
            await ws.send_bytes(kf)
            await self._until(lambda: len(self.media.sent_bytes) == tx_before + 1)

            # Congestion above HD's 8x limit drops P-frame
            self.media.write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 9
            pf = encode_wxv1_frame(1, WXCM_KIND_H264, 0x04, 2000, b"\x00\x00\x00\x01\x41\x9a")
            await ws.send_bytes(pf)
            await asyncio.sleep(0.03)
            self.assertEqual(len(self.media.sent_bytes), tx_before + 1)
            self.media.write_buffer_size = lambda: 0

            # 720p passthrough track update derives 1500 kbps
            await self.b.handle_call_event({
                "type": "track.updated",
                "callId": "vid-hd-1",
                "track": {
                    "media": "video", "id": 65537, "generation": 2, "direction": "send", "active": True,
                    "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1280, "maxHeight": 720, "maxFps": 15},
                },
            })
            st_720 = await self._next_json(ws, pred=lambda m: (m.get("videoSend") or {}).get("generation") == 2)
            self.assertEqual(st_720["videoSend"]["bitrateKbps"], 1500)
        finally:
            await ws.close()

        # 3) Conference invite state keeps videoMaxWidth/Height at SD 640x480 even on an HD daemon
        self.daemon.add_thread("999@chatroom", "Dev Group", kind="group")
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [{
            "invitationId": "inv-hd-check", "revision": 1, "groupId": "999@chatroom",
            "callerId": "wxid_alice", "callType": "video",
        }]})
        itok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        iws = await self._page(itok, video_caps=browser_hd)
        try:
            ist = await self._next_json(iws)
            self.assertEqual((ist.get("videoMaxWidth"), ist.get("videoMaxHeight")), (640, 480))
        finally:
            await iws.close()

    async def test_direct_hd_video_receive_caps_metadata_and_rx_buffer_v4_12_1(self):
        from bridge.webapp import VIDEO_WS_MAX_BUFFER, decode_wxv1_frame
        from bridge.webapp.calls import _sanitize_video_caps, _video_send_bitrate_kbps

        self.daemon.add_thread("wxid_alice", "Alice")
        host_hd = {"sendCodecs": ["h265", "h264", "jpeg"], "receiveCodecs": ["h265", "h264", "jpeg"],
                   "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}

        # 1) agent-wechat v4.12.1 (#1346): receive-only H.264 direct client still negotiates HD bounds
        rx_only_h264 = {"sendCodecs": ["jpeg"], "receiveCodecs": ["h264", "jpeg"],
                        "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        san = _sanitize_video_caps(rx_only_h264, host_caps=host_hd, allow_hd=True)
        self.assertEqual((san["maxWidth"], san["maxHeight"]), (1920, 1080))
        # Conference call still clamps receive-only H.264 to SD
        conf_rx = _sanitize_video_caps(rx_only_h264, host_caps=host_hd, allow_hd=False)
        self.assertEqual((conf_rx["maxWidth"], conf_rx["maxHeight"]), (640, 480))
        # Orientation-independent bitrate calculation handles portrait 1080x1920 and 480x640
        self.assertEqual(_video_send_bitrate_kbps(1080, 1920), 3375)
        self.assertEqual(_video_send_bitrate_kbps(720, 1280), 1500)
        self.assertEqual(_video_send_bitrate_kbps(480, 640), 600)

        # 2) Direct call with 1080p HD receive track (65538) + portrait SD receive track (65539):
        #    RX track metadata carries maxWidth/maxHeight and HD RX uses the 8x buffer ceiling.
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 4, "clientId": "ctl-hd-rx", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "directVideo": True,
                "conferenceCreate": True, "conferenceJoin": True, "conferenceInvite": True,
                "conferenceAudio": True, "conferenceVideo": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "videoCapabilities": host_hd,
        })
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 4,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": False,
                 "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65538, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "h264", "mode": "transcoded", "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}},
                {"media": "video", "id": 65539, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 480, "maxHeight": 640, "maxFps": 15}},
            ],
        }

        async def on_hd_rx_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-hd-rx-1", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-hd-rx-1", "ownerToken": "own-hdrx"}
            return None

        self.sock.on_command = on_hd_rx_cmd
        self.sock.commands.clear()
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-hd-rx-1", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        tok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(tok, video_caps=rx_only_h264)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": False, "videoCaps": rx_only_h264})
            st_active = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            ready_cmds = [c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready")]
            self.assertEqual((ready_cmds[-1]["video"]["maxWidth"], ready_cmds[-1]["video"]["maxHeight"]), (1920, 1080))
            tracks_by_id = {t["id"]: t for t in st_active["videoTracks"]}
            self.assertEqual((tracks_by_id[65538]["maxWidth"], tracks_by_id[65538]["maxHeight"]), (1920, 1080))
            self.assertEqual((tracks_by_id[65539]["maxWidth"], tracks_by_id[65539]["maxHeight"]), (480, 640))

            sess = self.b.web_app.sessions["vid-hd-rx-1"]
            self.assertIn("1920x1080", sess._rx_tracks_desc())
            self.assertIn("480x640", sess._rx_tracks_desc())

            # Simulate 3x SD buffer occupancy (192 KiB) on the browser WS transport:
            # - HD track 65538 (1920x1080) delivers its frame cleanly (limit is 8x = 512 KiB)
            # - Portrait SD track 65539 (480x640) drops & requests keyframe (limit stays 1x = 64 KiB)
            srv_ws = sess.active_ws
            fake_tr = srv_ws._req.transport
            orig_buf_fn = fake_tr.get_write_buffer_size
            fake_tr.get_write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 3
            try:
                kf_hd = b"\x00\x00\x00\x01\x65\x88\xaa"
                self.media.queue.put_nowait({
                    "type": "video.frame", "trackId": 65538, "kind": WXCM_KIND_H264,
                    "flags": 0x01, "timestampMicros": 1000, "payload": kf_hd,
                })
                msg_hd = await ws.receive(timeout=2.0)
                self.assertEqual(msg_hd.type, aiohttp.WSMsgType.BINARY)
                parsed_hd = decode_wxv1_frame(msg_hd.data)
                self.assertIsNotNone(parsed_hd)
                self.assertEqual((parsed_hd["id"], parsed_hd["payload"]), (65538, kf_hd))

                self.media.sent_json.clear()
                self.media.queue.put_nowait({
                    "type": "video.frame", "trackId": 65539, "kind": WXCM_KIND_H264,
                    "flags": 0x01, "timestampMicros": 2000, "payload": b"\x00\x00\x00\x01\x65\x88\xbb",
                })
                await self._until(lambda: any(
                    m.get("type") == "video.request_keyframe" and m.get("trackId") == 65539
                    for m in self.media.sent_json
                ))

                # Congestion above HD's 8x limit (9x) drops HD frame and requests keyframe
                fake_tr.get_write_buffer_size = lambda: VIDEO_WS_MAX_BUFFER * 9
                self.media.sent_json.clear()
                self.media.queue.put_nowait({
                    "type": "video.frame", "trackId": 65538, "kind": WXCM_KIND_H264,
                    "flags": 0x00, "timestampMicros": 3000, "payload": b"\x00\x00\x00\x01\x41\x9a",
                })
                await self._until(lambda: any(
                    m.get("type") == "video.request_keyframe" and m.get("trackId") == 65538
                    for m in self.media.sent_json
                ))
            finally:
                fake_tr.get_write_buffer_size = orig_buf_fn
        finally:
            await ws.close()

    async def test_hevc_receive_env_opt_in_default_off_and_passthrough_relay(self):
        from bridge.config import load_config
        from bridge.webapp import decode_wxv1_frame
        from bridge.webapp.calls import _sanitize_video_caps
        from bridge.wechat import WXCM_KIND_H265

        # 1) Config: call_hevc_receive defaults to False, lives in config.toml (CALL_HEVC_RECEIVE env ignored)
        cfg_path = Path(self.tmp.name) / "hevc_test.toml"
        base_env = {"TG_BOT_TOKEN": "123:abc", "WECHAT_TOKEN": "tok"}
        self.assertFalse(load_config(cfg_path, base_env).bridge.call_hevc_receive)
        self.assertFalse(load_config(cfg_path, {**base_env, "CALL_HEVC_RECEIVE": "true"}).bridge.call_hevc_receive)
        cfg_path.write_text("[bridge]\ncall_hevc_receive = true\n", encoding="utf-8")
        self.assertTrue(load_config(cfg_path, base_env).bridge.call_hevc_receive)
        with self.assertRaises(ValueError):
            BridgeConfig(call_hevc_receive="maybe")  # type: ignore[arg-type]

        # 2) Sanitizer strips h265 by default, allows h265 ONLY in receiveCodecs when opted in (never sendCodecs)
        host_hd = {"sendCodecs": ["h265", "h264", "jpeg"], "receiveCodecs": ["h265", "h264", "jpeg"],
                   "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        raw_hevc = {"sendCodecs": ["h265", "jpeg"], "receiveCodecs": ["h265", "jpeg"],
                    "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        off = _sanitize_video_caps(raw_hevc, host_caps=host_hd, allow_hd=True)
        self.assertEqual(off["sendCodecs"], ["jpeg"])
        self.assertEqual(off["receiveCodecs"], ["jpeg"])
        self.assertEqual((off["maxWidth"], off["maxHeight"]), (640, 480))

        on = _sanitize_video_caps(raw_hevc, host_caps=host_hd, allow_hd=True, allow_hevc_receive=True)
        self.assertEqual(on["sendCodecs"], ["jpeg"])
        self.assertEqual(on["receiveCodecs"], ["h265", "jpeg"])
        self.assertEqual((on["maxWidth"], on["maxHeight"]), (1920, 1080))

        # Page HTML injects hevcReceive=false by default and true when enabled
        resp_off = self.b.web_app._call_page_response()
        self.assertIn(b'"hevcReceive": false', resp_off.body)
        self.b.cfg.bridge.call_hevc_receive = True
        resp_on = self.b.web_app._call_page_response()
        self.assertIn(b'"hevcReceive": true', resp_on.body)

        # 3) End-to-end direct call with CALL_HEVC_RECEIVE=true negotiates h265 receive and relays kind=2 WXV1 frames
        self.daemon.add_thread("wxid_alice", "Alice")
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 4, "clientId": "ctl-hevc", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "directVideo": True,
                "conferenceCreate": True, "conferenceJoin": True, "conferenceInvite": True,
                "conferenceAudio": True, "conferenceVideo": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "videoCapabilities": host_hd,
        })
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 4,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65538, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "h265", "mode": "passthrough", "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}},
            ],
        }

        async def on_hevc_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-hevc-1", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-hevc-1", "ownerToken": "own-hevc"}
            return None

        self.sock.on_command = on_hevc_cmd
        self.sock.commands.clear()
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-hevc-1", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        tok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        browser_hevc = {"sendCodecs": ["h264", "jpeg"], "receiveCodecs": ["h265", "h264", "jpeg"],
                        "maxWidth": 1920, "maxHeight": 1080, "maxFps": 15}
        ws = await self._page(tok, video_caps=browser_hevc)
        try:
            await self._next_json(ws)
            await ws.send_json({"type": "answer", "cameraEnabled": False, "videoCaps": browser_hevc})
            st_active = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            ready_cmds = [c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready")]
            self.assertEqual(ready_cmds[-1]["video"]["receiveCodecs"], ["h265", "h264", "jpeg"])
            self.assertEqual(st_active["videoTracks"][0]["codec"], "h265")
            hevc_kf = b"\x00\x00\x00\x01\x40\x01\x0c\x01\x00\x00\x00\x01\x26\x01\xaf"
            self.media.queue.put_nowait({
                "type": "video.frame", "trackId": 65538, "kind": WXCM_KIND_H265,
                "flags": 0x05, "timestampMicros": 5000, "payload": hevc_kf,
            })
            msg = await ws.receive(timeout=2.0)
            parsed = decode_wxv1_frame(msg.data)
            self.assertIsNotNone(parsed)
            self.assertEqual((parsed["kind"], parsed["flags"], parsed["payload"]), (WXCM_KIND_H265, 0x05, hevc_kf))
        finally:
            await ws.close()

    async def test_direct_hd_24fps_negotiation_and_clamping_v4_13_0(self):
        from bridge.webapp.calls import _sanitize_video_caps

        self.daemon.add_thread("wxid_alice", "Alice")
        host_hd24 = {
            "sendCodecs": ["h265", "h264", "jpeg"],
            "receiveCodecs": ["h265", "h264", "jpeg"],
            "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24,
        }
        host_hd15 = {**host_hd24, "maxFps": 15}
        host_hd30 = {**host_hd24, "maxFps": 30}
        browser_hd24 = {
            "sendCodecs": ["h264", "jpeg"],
            "receiveCodecs": ["h264", "jpeg"],
            "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24,
        }
        # 1) Sanitization: direct compressed tracks allow up to 24 fps on v4.13.0+ daemons,
        #    clamp future >24 hosts to 24, clamp legacy 15 fps hosts to 15, and keep conference/JPEG at 15.
        self.assertEqual(
            _sanitize_video_caps(browser_hd24, host_caps=host_hd24, allow_hd=True)["maxFps"], 24,
        )
        self.assertEqual(
            _sanitize_video_caps({**browser_hd24, "maxFps": 30}, host_caps=host_hd30, allow_hd=True)["maxFps"], 24,
        )
        self.assertEqual(
            _sanitize_video_caps(browser_hd24, host_caps=host_hd15, allow_hd=True)["maxFps"], 15,
        )
        self.assertEqual(
            _sanitize_video_caps(browser_hd24, host_caps=host_hd24, allow_hd=False)["maxFps"], 15,
        )
        self.assertEqual(
            _sanitize_video_caps(
                {"sendCodecs": ["jpeg"], "receiveCodecs": ["jpeg"], "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24},
                host_caps=host_hd24, allow_hd=True,
            )["maxFps"],
            15,
        )
        self.assertEqual(
            _sanitize_video_caps(
                {"sendCodecs": ["jpeg"], "receiveCodecs": ["h264", "jpeg"], "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24},
                host_caps=host_hd24, allow_hd=True,
            )["maxFps"],
            24,
        )

        # 2) End-to-end v4.13.0 daemon hello with maxFps=24 -> state exposes videoMaxFps=24,
        #    call.ready advertises maxFps=24, and negotiated 24 fps track flows through to browser state.
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 4, "clientId": "ctl-hd24", "conferenceInvitations": [],
            "capabilities": {
                "directAudio": True, "directVideo": True,
                "conferenceCreate": True, "conferenceJoin": True, "conferenceInvite": True,
                "conferenceAudio": True, "conferenceVideo": True,
            },
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "videoCapabilities": host_hd24,
        })
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 4,
            "sendTracks": [
                {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}},
            ],
            "receiveTracks": [
                {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                 "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                {"media": "video", "id": 65538, "generation": 1, "direction": "receive",
                 "participantId": "wxid_alice", "active": True,
                 "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}},
            ],
        }

        async def on_hd24_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": "vid-hd24-1", "revision": 3, "kind": "direct", "callType": "video",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": "vid-hd24-1", "ownerToken": "own-hd24"}
            return None

        self.sock.on_command = on_hd24_cmd
        self.sock.commands.clear()
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": "vid-hd24-1", "revision": 2, "kind": "direct", "callType": "video", "callerId": "wxid_alice"}})
        tok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        ws = await self._page(tok, video_caps=browser_hd24)
        try:
            st0 = await self._next_json(ws)
            self.assertEqual((st0.get("videoMaxWidth"), st0.get("videoMaxHeight"), st0.get("videoMaxFps")), (1920, 1080, 24))
            await ws.send_json({"type": "answer", "cameraEnabled": True, "videoCaps": browser_hd24})
            st_active = await self._next_json(ws, pred=lambda m: m.get("phase") == "active")
            ready_cmds = [c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready")]
            self.assertEqual(ready_cmds[-1]["video"]["maxFps"], 24)
            self.assertEqual(st_active["videoSend"]["maxFps"], 24)
        finally:
            await ws.close()

        # 3) Conference invite state keeps videoMaxFps at 15 even on a 24 fps HD daemon
        self.daemon.add_thread("999@chatroom", "Dev Group", kind="group")
        await self.b.handle_call_event({"type": "conference.invitations", "invitations": [{
            "invitationId": "inv-hd24-check", "revision": 1, "groupId": "999@chatroom",
            "callerId": "wxid_alice", "callType": "video",
        }]})
        itok = _button_urls(self.b.bot.sent[-1])[0].rsplit("/", 1)[1]
        iws = await self._page(itok, video_caps=browser_hd24)
        try:
            ist = await self._next_json(iws)
            self.assertEqual((ist.get("videoMaxWidth"), ist.get("videoMaxHeight"), ist.get("videoMaxFps")), (640, 480, 15))
        finally:
            await iws.close()


class BrowserAudioAndVideoJsTests(unittest.TestCase):
    def test_worklet_upsampling_downsampling_tx_gate_and_smooth_jitter_buffer(self):
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        worklet_path = (Path(__file__).resolve().parent.parent / "bridge" / "web" / "worklet.js").as_posix()
        script = f"""
const fs = require('fs');
const code = fs.readFileSync({json.dumps(worklet_path)}, 'utf8');

function makeEnv(sr) {{
  let Cls = null;
  const fn = new Function('sampleRate', 'AudioWorkletProcessor', 'registerProcessor', code);
  class BaseProc {{
    constructor() {{
      this.emitted = [];
      this.port = {{
        onmessage: null,
        postMessage: (buf) => this.emitted.push(new Int16Array(buf)),
      }};
    }}
  }}
  fn(sr, BaseProc, (name, c) => {{ Cls = c; }});
  return Cls;
}}

// 1) 8 kHz Bluetooth HFP -> 16 kHz upsampling emits exact 2x sample count with linear interpolation and no NaN
const Proc8k = makeEnv(8000);
const p8 = new Proc8k({{processorOptions: {{net: 16000, frame: 320}}}});
const outCh8 = new Float32Array(128);
for (let block = 0; block < 10; block++) {{
  const inp = new Float32Array(80);
  for (let i = 0; i < 80; i++) inp[i] = ((block * 80 + i) / 800) * 0.8;
  p8.process([[inp]], [[outCh8]]);
}}
if (p8.emitted.length !== 5) throw new Error('Expected 5 frames (1600 samples), got ' + p8.emitted.length);
for (const fr of p8.emitted) {{
  for (let i = 0; i < fr.length; i++) {{
    if (Number.isNaN(fr[i])) throw new Error('NaN in upsampled frame');
  }}
}}
if (!(p8.emitted[4][319] > 20000)) throw new Error('Unexpected tail sample: ' + p8.emitted[4][319]);

// 2) tx=false gate suppresses mic frame allocations/messages while muted or before active
const Proc48k = makeEnv(48000);
const p48 = new Proc48k({{processorOptions: {{net: 16000, frame: 320}}}});
p48.port.onmessage({{data: {{t: 'tx', on: false}}}});
for (let k = 0; k < 20; k++) p48.process([[new Float32Array(128).fill(0.5)]], [[new Float32Array(128)]]);
if (p48.emitted.length !== 0) throw new Error('Expected 0 frames while tx=false');

// 3) Jitter buffer: >160ms drifts down smoothly, and underrun decays smoothly without hard jump to 0
const rxPcm = new Int16Array(4800).fill(16384); // 300ms @ 16kHz (> 160ms soft threshold)
p48.port.onmessage({{data: {{t: 'pcm', id: 2, pcm: rxPcm}}}});
const playBuf = new Float32Array(128);
p48.process([[]], [[playBuf]]);
const tr = p48.tracks.get(2);
const expectedNominalR = 128 * (16000 / 48000);
if (!(tr.r > expectedNominalR * 1.01)) throw new Error('Expected drift catch-up > 1.01x, got ' + tr.r);

// Drain until underrun and verify smooth exponential release (non-zero decay sample instead of hard 0 step)
while (tr.w - tr.r >= 2) p48.process([[]], [[playBuf]]);
const tailBuf = new Float32Array(128);
tr.last = 0.5;
tr.on = true;
tr.r = tr.w; // force immediate underrun at sample 0
p48.process([[]], [[tailBuf]]);
if (!(tailBuf[0] > 0.35 && tailBuf[0] < 0.5 && tailBuf[20] < 0.05)) {{
  throw new Error('Expected smooth decay on underrun, got ' + tailBuf[0] + ', ' + tailBuf[20]);
}}

// 4) Residual Echo Suppression: far-end speakerphone bleed (& acoustic tail) is attenuated, while near-end double-talk opens immediately
const pAec = new Proc48k({{processorOptions: {{net: 16000, frame: 320}}}});
const farSpeech = new Int16Array(4800).fill(18000); // ~0.55 amplitude far-end speech (300ms @ 16kHz)
pAec.port.onmessage({{data: {{t: 'pcm', id: 9, pcm: farSpeech}}}});
const echoBleed = new Float32Array(128).fill(0.04); // weak speaker bleed (< dtThresh)
for (let k = 0; k < 20; k++) pAec.process([[echoBleed]], [[new Float32Array(128)]]);
if (pAec.emitted.length < 2) throw new Error('Expected >=2 mic frames during echo suppression, got ' + pAec.emitted.length);
const suppressedPeak = Math.max(...Array.from(pAec.emitted[pAec.emitted.length - 1], (x) => Math.abs(x)));
// Without suppression 0.04 * 32767 = 1310; steady-state after ~3ms click-free ramp (~0.16x) must be < 400
if (!(suppressedPeak < 400)) throw new Error('Expected speakerphone bleed < 400, got ' + suppressedPeak);

// Acoustic tail hold: right after far-end track drops, ~140ms decay envelope still suppresses room reverb bleed
pAec.port.onmessage({{data: {{t: 'drop', id: 9}}}});
pAec.emitted.length = 0;
for (let k = 0; k < 10; k++) pAec.process([[echoBleed]], [[new Float32Array(128)]]);
if (!pAec.emitted.length) throw new Error('Expected frame during acoustic tail');
const tailBleedPeak = Math.max(...Array.from(pAec.emitted[0], (x) => Math.abs(x)));
if (!(tailBleedPeak < 400)) throw new Error('Expected reverb tail bleed < 400, got ' + tailBleedPeak);

// Now local user interrupts loudly (double-talk = 0.5 amplitude): micGain opens right back up
pAec.emitted.length = 0;
pAec.port.onmessage({{data: {{t: 'pcm', id: 9, pcm: farSpeech}}}});
const doubleTalk = new Float32Array(128).fill(0.5);
for (let k = 0; k < 20; k++) pAec.process([[doubleTalk]], [[new Float32Array(128)]]);
const dtPeak = Math.max(...Array.from(pAec.emitted[pAec.emitted.length - 1], (x) => Math.abs(x)));
if (!(dtPeak > 15000)) throw new Error('Expected double-talk speech preserved (>15000), got ' + dtPeak);

// Hands-free speaker=true mode applies even stronger bleed attenuation while preserving double-talk
const pSpk = new Proc48k({{processorOptions: {{net: 16000, frame: 320}}}});
pSpk.port.onmessage({{data: {{t: 'speaker', on: true}}}});
pSpk.port.onmessage({{data: {{t: 'pcm', id: 9, pcm: farSpeech}}}});
for (let k = 0; k < 20; k++) pSpk.process([[echoBleed]], [[new Float32Array(128)]]);
const spkSuppressedPeak = Math.max(...Array.from(pSpk.emitted[pSpk.emitted.length - 1], (x) => Math.abs(x)));
if (!(spkSuppressedPeak < suppressedPeak)) {{
  throw new Error('Expected speaker=true stronger suppression (' + spkSuppressedPeak + ' vs ' + suppressedPeak + ')');
}}

console.log('WORKLET_OK');
"""
        res = subprocess.run([node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("WORKLET_OK", res.stdout)

    def test_call_html_reconnect_reattach_portrait_h264_and_ui_states_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        scripts = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)
        self.assertEqual(len(scripts), 2)
        main_js = scripts[1]

        harness = f"""
const vm = require('vm');
const timers = [];
let nextTimerId = 1;
function makeEl(id) {{
  return {{
    id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
    style: {{}}, children: [], listeners: {{}},
    videoWidth: 480, videoHeight: 640, readyState: 4, srcObject: null,
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
    removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    play() {{ return Promise.resolve(); }},
    getBoundingClientRect() {{ return {{left: 200, top: 70, width: 100, height: 133}}; }},
    getContext() {{
      return {{
        save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}},
      }};
    }},
  }};
}}
const els = {{}};
['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
  els[id] = makeEl(id);
}});
els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

const sockets = [];
class FakeWS {{
  constructor(url) {{
    this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = [];
    sockets.push(this);
  }}
  send(d) {{ this.sent.push(d); }}
  close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
}}

let camStops = 0, oscCount = 0;
const encoderConfigs = [], encodedKeyFlags = [];
class FakeVideoEncoder {{
  static isConfigSupported(cfg) {{ return Promise.resolve({{supported: cfg.codec === 'avc1.42001e'}}); }}
  constructor(init) {{ this._out = init.output; this.state = 'unconfigured'; this.encodeQueueSize = 0; }}
  configure(cfg) {{ encoderConfigs.push(cfg); this.state = 'configured'; }}
  encode(vf, opts) {{
    encodedKeyFlags.push(!!(opts && opts.keyFrame));
    const payload = new Uint8Array([0, 0, 0, 1, opts && opts.keyFrame ? 0x65 : 0x41]);
    this._out({{
      type: opts && opts.keyFrame ? 'key' : 'delta',
      timestamp: vf.timestamp || 1000,
      byteLength: payload.byteLength,
      copyTo: (dst) => dst.set(payload),
    }});
  }}
  close() {{ this.state = 'closed'; }}
}}
class FakeVideoFrame {{
  constructor(src, opts) {{ this.timestamp = (opts && opts.timestamp) || 0; }}
  close() {{}}
}}

const workletMsgs = [];
let aecAudioPlayed = 0, aecDisconnectedDest = 0, aecClosedCount = 0, lastAnswerSdp = '';
class FakeRTCPeerConnection {{
  constructor() {{
    this.localDescription = null; this.remoteDescription = null;
    this.onicecandidate = null; this.ontrack = null; this.iceConnectionState = 'connected';
    FakeRTCPeerConnection.peers.push(this);
  }}
  addTrack(tr, stream) {{ this._track = tr; this._stream = stream; }}
  addIceCandidate() {{ return Promise.resolve(); }}
  createOffer() {{ return Promise.resolve({{type: 'offer', sdp: 'v=0\\r\\na=rtpmap:111 opus/48000/2\\r\\na=fmtp:111 minptime=10;useinbandfec=1\\r\\n'}}); }}
  createAnswer() {{ return Promise.resolve({{type: 'answer', sdp: 'v=0\\r\\na=rtpmap:111 opus/48000/2\\r\\na=fmtp:111 useinbandfec=1\\r\\n'}}); }}
  setLocalDescription(d) {{
    this.localDescription = d;
    if (d && d.type === 'answer') lastAnswerSdp = d.sdp || '';
    return Promise.resolve();
  }}
  setRemoteDescription(d) {{
    this.remoteDescription = d;
    if (d && d.type === 'offer' && this.ontrack) {{
      const peer1 = FakeRTCPeerConnection.peers[FakeRTCPeerConnection.peers.length - 2];
      Promise.resolve().then(() => this.ontrack && this.ontrack({{
        track: peer1 && peer1._track,
        streams: [{{id: 'loopback-stream'}}],
      }}));
    }}
    return Promise.resolve();
  }}
  close() {{ aecClosedCount++; this.iceConnectionState = 'closed'; }}
}}
FakeRTCPeerConnection.peers = [];

class FakeAudioContext {{
  constructor() {{
    this.state = 'running'; this.currentTime = 0; this.destination = {{isDest: true}};
    this.audioWorklet = {{ addModule: () => Promise.resolve() }};
  }}
  resume() {{ this.state = 'running'; return Promise.resolve(); }}
  close() {{ this.state = 'closed'; }}
  createMediaStreamSource() {{ return {{connect() {{}}}}; }}
  createMediaStreamDestination() {{
    return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}};
  }}
  createOscillator() {{
    oscCount++;
    return {{type: 'sine', frequency: {{value: 0}}, connect() {{}}, start() {{}}, stop() {{}}, disconnect() {{}}}};
  }}
  createGain() {{
    const g = {{
      gain: {{
        value: 1,
        setValueAtTime(v) {{ this.value = v; }},
        linearRampToValueAtTime(v) {{ this.value = v; }},
        setTargetAtTime(v) {{ this.value = v; }},
      }},
      connect() {{}},
      disconnect(target) {{ if (target && target.isDest) aecDisconnectedDest++; }},
    }};
    FakeAudioContext.gains.push(g);
    return g;
  }}
  createDynamicsCompressor() {{
    return {{
      threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}},
      connect() {{}},
      disconnect(target) {{ if (target && target.isDest) aecDisconnectedDest++; }},
    }};
  }}
}}
FakeAudioContext.gains = [];
class FakeWorkletNode {{
  constructor() {{
    this.port = {{ onmessage: null, postMessage: (m) => workletMsgs.push(m) }};
  }}
  connect() {{}}
}}

const decoderConfigs = [], decodedChunks = [];
let rejectLevel51 = false;
class FakeVideoDecoder {{
  static isConfigSupported(cfg) {{ return Promise.resolve({{supported: true}}); }}
  constructor(init) {{ this._out = init.output; this._err = init.error; this.state = 'unconfigured'; }}
  configure(cfg) {{
    if (rejectLevel51 && cfg.codec.endsWith('33')) throw new Error('Level 5.1 unsupported on hw decoder');
    decoderConfigs.push(cfg);
    this.state = 'configured';
  }}
  decode(chunk) {{
    decodedChunks.push(chunk);
    this._out({{displayWidth: 640, displayHeight: 480, codedWidth: 640, codedHeight: 480, close() {{}}}});
  }}
  close() {{ this.state = 'closed'; }}
}}
class FakeEncodedVideoChunk {{
  constructor(init) {{ this.type = init.type; this.timestamp = init.timestamp; this.data = init.data; }}
}}

const sandbox = {{
  window: null, document: null, navigator: null, location: {{
    protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
    pathname: '/wxcall/call/tok123456', search: '', hash: '',
  }},
  URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
  Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, ArrayBuffer, Math, JSON, Date, Number, String,
  Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
  performance: {{now: () => 100}},
  VideoEncoder: FakeVideoEncoder, VideoDecoder: FakeVideoDecoder, EncodedVideoChunk: FakeEncodedVideoChunk,
  VideoFrame: FakeVideoFrame, AudioWorkletNode: FakeWorkletNode, RTCPeerConnection: FakeRTCPeerConnection,
  setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
  clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
  setInterval: (fn, ms) => nextTimerId++,
  clearInterval: () => {{}},
}};
sandbox.window = Object.assign(sandbox, {{
  isSecureContext: true, innerWidth: 390, innerHeight: 844, AudioContext: FakeAudioContext,
}});
sandbox.window.parent = sandbox.window;
sandbox.document = {{
  body: makeEl('body'),
  getElementById: (id) => els[id] || makeEl(id),
  createElement: (tag) => {{
    const el = makeEl(tag);
    if (tag === 'audio') el.play = () => {{ aecAudioPlayed++; el.paused = false; return Promise.resolve(); }};
    el.pause = () => {{ el.paused = true; }};
    return el;
  }},
  createTextNode: (t) => ({{textContent: t}}),
  addEventListener: () => {{}},
  hidden: false,
}};
sandbox.navigator = {{
  userAgent: 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0.0.0 Mobile Safari/537.36',
  mediaDevices: {{
    getUserMedia: (c) => Promise.resolve({{
      getTracks: () => [{{stop: () => {{ if (c && c.video) camStops++; }}}}],
    }}),
  }},
}};

vm.runInNewContext({json.dumps(main_js)}, sandbox);

(async () => {{
  const ws1 = sockets[0];
  ws1.readyState = 1;
  await ws1.onopen();
  await new Promise((r) => setImmediate(r));

  // Initial ringing video call state
  ws1.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});

  // Click "视频接听" -> starts both mic & camera in parallel and sends answer
  const ansBtn = els.actions.children[1];
  ansBtn.onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const ansPayload = JSON.parse(ws1.sent[ws1.sent.length - 1]);
  if (ansPayload.type !== 'answer' || ansPayload.cameraEnabled !== true) {{
    throw new Error('Expected answer with cameraEnabled=true, got ' + JSON.stringify(ansPayload));
  }}

  // Active video call with H.264 send track -> portrait 480x640 encodes as 640x480 with latencyMode='realtime'
  ws1.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 640, maxHeight: 480, maxFps: 5, bitrateKbps: 600, active: true}},
    videoTracks: [], participants: [],
  }})}});

  // Run 12 capture ticks (at 5 fps, periodic keyframe must fire at frame 0 and frame 10 = fps * 2)
  for (let step = 0; step < 12; step++) {{
    const t = timers.find((x) => x.ms <= 250);
    if (!t) break;
    timers.splice(timers.indexOf(t), 1);
    t.fn();
  }}
  if (!encoderConfigs.length || encoderConfigs[0].width !== 640 || encoderConfigs[0].height !== 480) {{
    throw new Error('Expected portrait 480x640 rotated H.264 encoder to be 640x480, got ' + JSON.stringify(encoderConfigs[0]));
  }}
  if (encoderConfigs[0].latencyMode !== 'realtime') {{
    throw new Error('Expected latencyMode=realtime, got ' + JSON.stringify(encoderConfigs[0]));
  }}
  if (!encodedKeyFlags[0] || !encodedKeyFlags[10]) {{
    throw new Error('Expected periodic IDR keyframe at frame 0 and 10, got ' + JSON.stringify(encodedKeyFlags));
  }}

  // Uplink congestion > 48KB drops video & marks forceKeyframe so next clear frame is keyframe
  ws1.bufferedAmount = 60000;
  const tDrop = timers.find((x) => x.ms <= 250);
  timers.splice(timers.indexOf(tDrop), 1);
  tDrop.fn();
  ws1.bufferedAmount = 0;
  const tRec = timers.find((x) => x.ms <= 250);
  timers.splice(timers.indexOf(tRec), 1);
  tRec.fn();
  if (!encodedKeyFlags[encodedKeyFlags.length - 1]) {{
    throw new Error('Expected forced IDR keyframe immediately after uplink buffer drop');
  }}

  // Dynamic H.264 SPS codec detection:
  // 1) Initial hardware H.264 Constrained Baseline 3.1 (`00 00 00 01 67 42 c0 1f`) -> configures avc1.42c01f
  // 2) Mid-call switch to agent-wechat #685 Vcodec1 CABAC Main Profile Level 5.1 (`00 00 00 01 67 4d 40 33`) -> reconfigures avc1.4d4033
  // 3) Strict mobile decoder rejecting Level 5.1 (`avc1.4d4033`) -> falls back cleanly to `avc1.4d4029` on the same keyframe!
  function wxv1Frame(trackId, kind, flags, ts, payloadBytes) {{
    const out = new Uint8Array(20 + payloadBytes.length);
    out.set([0x57, 0x58, 0x56, 0x31, kind, flags, 0, 0], 0);
    const dv = new DataView(out.buffer);
    dv.setUint32(8, trackId, false);
    dv.setUint32(16, ts, false);
    out.set(payloadBytes, 20);
    return out.buffer;
  }}
  ws1.onmessage({{data: wxv1Frame(65538, 3, 0x05, 10000, [0, 0, 0, 1, 0x67, 0x42, 0xc0, 0x1f, 0, 0, 0, 1, 0x68, 0xce, 0x3c, 0x80, 0, 0, 0, 1, 0x65, 0x88])}});
  if (decoderConfigs.length !== 1 || decoderConfigs[0].codec !== 'avc1.42c01f') {{
    throw new Error('Expected initial SPS codec avc1.42c01f, got ' + JSON.stringify(decoderConfigs));
  }}
  // Subsequent P-frame reuses existing configured decoder without reconfiguring
  ws1.onmessage({{data: wxv1Frame(65538, 3, 0x04, 30000, [0, 0, 0, 1, 0x41, 0x9a])}});
  if (decoderConfigs.length !== 1 || decodedChunks.length !== 2) {{
    throw new Error('Expected P-frame to decode without reconfiguring, got ' + decoderConfigs.length + '/' + decodedChunks.length);
  }}
  // Mid-call QoS switch to Vcodec1 CABAC Main Profile Level 5.1 (preceded by AUD NALU 0x09)
  ws1.onmessage({{data: wxv1Frame(65538, 3, 0x05, 50000, [0, 0, 0, 1, 0x09, 0xf0, 0, 0, 0, 1, 0x67, 0x4d, 0x40, 0x33, 0, 0, 0, 1, 0x65, 0x88])}});
  if (decoderConfigs.length !== 2 || decoderConfigs[1].codec !== 'avc1.4d4033') {{
    throw new Error('Expected mid-call Vcodec1 SPS reconfiguration to avc1.4d4033, got ' + JSON.stringify(decoderConfigs));
  }}
  // Track 2 on a strict mobile hardware decoder rejecting Level 5.1 (`33`) falls back to Level 4.1 (`avc1.4d4029`)
  rejectLevel51 = true;
  ws1.onmessage({{data: wxv1Frame(65539, 3, 0x05, 70000, [0, 0, 1, 0x67, 0x4d, 0x40, 0x33, 0, 0, 1, 0x65, 0x88])}});
  rejectLevel51 = false;
  if (decoderConfigs.length !== 3 || decoderConfigs[2].codec !== 'avc1.4d4029' || decodedChunks.length !== 4) {{
    throw new Error('Expected Level 5.1 rejection fallback to avc1.4d4029, got ' + JSON.stringify(decoderConfigs));
  }}
  ws1.onmessage({{data: JSON.stringify({{type: 'video_drop', trackId: 65538}})}});
  ws1.onmessage({{data: JSON.stringify({{type: 'video_drop', trackId: 65539}})}});

  // Simulate WS drop + reconnect: camera must NOT stop, and attach must be sent automatically!
  const stopsBefore = camStops;
  ws1.close();
  if (camStops !== stopsBefore) throw new Error('Camera was erroneously stopped during WS reconnect!');
  const reconnTimer = timers.find((x) => x.ms === 300);
  timers.splice(timers.indexOf(reconnTimer), 1);
  reconnTimer.fn();
  const ws2 = sockets[1];
  ws2.readyState = 1;
  await ws2.onopen();
  await new Promise((r) => setImmediate(r));
  // Server sends initial post-reconnect state with mine=false
  ws2.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: false, muted: false, camera: true, elapsed: 3, videoCall: true, videoEnabled: true,
    rate: 16000, frame: 320, videoSend: null, videoTracks: [], participants: [],
  }})}});
  if (camStops !== stopsBefore) throw new Error('Camera was stopped before attach completed!');
  const attachMsg = JSON.parse(ws2.sent[ws2.sent.length - 1]);
  if (attachMsg.type !== 'attach' || attachMsg.cameraEnabled !== true) {{
    throw new Error('Expected automatic attach with cameraEnabled=true on reconnect, got ' + JSON.stringify(attachMsg));
  }}

  // Outgoing calling state shows PiP self-preview, triggers 450Hz ringback oscillator, keeps unity gain in video mode, and does NOT show speaker toggle before connected
  ws2.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'calling', title: '微信视频通话', name: 'Alice', status: '🔔 对方响铃中…',
    mine: true, muted: false, camera: true, videoCall: true, videoEnabled: true, rate: 16000, frame: 320,
  }})}});
  const voiceGainNode = FakeAudioContext.gains[0];
  if (voiceGainNode.gain.value !== 1) {{
    throw new Error('Expected video call voiceGain=1, got ' + voiceGainNode.gain.value);
  }}
  if (els.pip.hidden) throw new Error('Expected self-preview PiP to be visible during outgoing video calling');
  if (oscCount < 1) throw new Error('Expected ringback tone oscillator during outgoing calling');
  const callingLabels = els.actions.children.map((b) => b.children.map((c) => c.textContent || '').join(''));
  if (callingLabels.some((l) => l.includes('扬声器'))) {{
    throw new Error('Outgoing ringing state should not show speaker toggle before connected: ' + JSON.stringify(callingLabels));
  }}

  // 1-on-1 pure voice call on v3 daemon hides camera button, shows speakerphone toggle, and displays remoteMuted status
  ws2.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 5, group: false,
    videoCall: false, videoEnabled: true, videoSend: null, remoteMuted: true, videoTracks: [], participants: [],
  }})}});
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
  const btnLabels = els.actions.children.map((b) => b.children.map((c) => c.textContent || '').join(''));
  if (btnLabels.some((l) => l.includes('摄像头'))) {{
    throw new Error('Pure 1:1 voice call should not show camera button, got ' + JSON.stringify(btnLabels));
  }}
  if (JSON.stringify(btnLabels) !== JSON.stringify(['麦克风已开', '扬声器已关', '挂断'])) {{
    throw new Error('Expected voice call buttons [麦克风已开, 扬声器已关, 挂断], got ' + JSON.stringify(btnLabels));
  }}
  const statusText = els.status.children.map((c) => c.textContent || '').join('');
  if (statusText !== '对方已静音') throw new Error('Expected 对方已静音, got ' + statusText);
  if (camStops <= stopsBefore) throw new Error('Expected camera hardware stream to be stopped when camera=false');

  // Verify Chromium RTCPeerConnection loopback AEC activated & tuned Opus SDP
  if (aecAudioPlayed < 1 || aecDisconnectedDest < 1) {{
    throw new Error('Expected Chromium RTCPeerConnection loopback AEC to route through <audio>, got played=' + aecAudioPlayed + ', disc=' + aecDisconnectedDest);
  }}
  if (!lastAnswerSdp.includes('maxaveragebitrate=64000') || !lastAnswerSdp.includes('ptime=10') || !lastAnswerSdp.includes('usedtx=0')) {{
    throw new Error('Expected Opus low-latency SDP tuning, got ' + lastAnswerSdp);
  }}

  // Mobile voice call defaults to softer earpiece gain (0.45) instead of full-scale 1.0
  if (voiceGainNode.gain.value !== 0.45) {{
    throw new Error('Expected mobile earpiece default voiceGain=0.45, got ' + voiceGainNode.gain.value);
  }}

  // Toggle speakerphone ON in Android voice call -> button becomes 扬声器已开, voiceGain boosts to 1.8, worklet speaker=true, and Android routes directly to loudspeaker
  const closedBeforeSpk = aecClosedCount;
  els.actions.children[1].onclick();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
  const onLabels = els.actions.children.map((b) => b.children.map((c) => c.textContent || '').join(''));
  if (onLabels[1] !== '扬声器已开' || !els.actions.children[1].className.includes(' on')) {{
    throw new Error('Expected highlighted 扬声器已开 button, got ' + onLabels[1] + ' / ' + els.actions.children[1].className);
  }}
  if (voiceGainNode.gain.value !== 1.8) {{
    throw new Error('Expected hands-free voiceGain=1.8, got ' + voiceGainNode.gain.value);
  }}
  if (!workletMsgs.some((m) => m && m.t === 'speaker' && m.on === true)) {{
    throw new Error('Expected worklet speaker=true message');
  }}
  if (aecClosedCount < closedBeforeSpk + 2) {{
    throw new Error('Expected Android speakerphone ON to exit telephony loopback to media loudspeaker');
  }}

  // Toggle speakerphone OFF -> button returns to 扬声器已关, voiceGain restores to earpiece 0.45, and AEC loopback re-engages
  const playedBeforeOff = aecAudioPlayed;
  els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const offLabels = els.actions.children.map((b) => b.children.map((c) => c.textContent || '').join(''));
  if (offLabels[1] !== '扬声器已关' || voiceGainNode.gain.value !== 0.45 || aecAudioPlayed <= playedBeforeOff) {{
    throw new Error('Expected speakerphone OFF to restore 扬声器已关, gain=0.45, and AEC loopback, got gain=' + voiceGainNode.gain.value);
  }}

  ws2.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ended', title: '微信语音通话', name: 'Alice', status: '⚪ 通话已结束', mine: false,
  }})}});
  if (aecClosedCount < closedBeforeSpk + 4) throw new Error('Expected loopback RTCPeerConnections to close on call end, got ' + aecClosedCount);

  console.log('CALL_HTML_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("CALL_HTML_OK", res.stdout)

    def test_desktop_voice_call_speakerphone_setsinkid_and_picker_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
function makeEl(id) {{
  return {{
    id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
    style: {{}}, children: [], listeners: {{}},
    classList: {{ _set: new Set(), add(c) {{ this._set.add(c); }}, remove(c) {{ this._set.delete(c); }}, toggle() {{}}, contains(c) {{ return this._set.has(c); }} }},
    appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
    removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
    addEventListener() {{}},
    play() {{ return Promise.resolve(); }},
    pause() {{}},
    getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
    getContext() {{ return {{}}; }},
  }};
}}
const els = {{}};
['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{ els[id] = makeEl(id); }});
const sockets = [];
class FakeWS {{
  constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
  send(d) {{ this.sent.push(d); }}
  close() {{ this.readyState = 3; }}
}}
const ctxSinks = [], elSinks = [], desktopGains = [];
let outputs = [
  {{kind: 'audiooutput', deviceId: 'default', label: 'Default - Headphones (USB)'}},
  {{kind: 'audiooutput', deviceId: 'hp-usb', label: 'USB Headset'}},
  {{kind: 'audiooutput', deviceId: 'spk-builtin', label: 'MacBook Pro Speakers'}},
];
let pickerCalls = 0;
class FakeAudioContext {{
  constructor() {{
    this.state = 'running'; this.currentTime = 0; this.destination = {{}};
    this.audioWorklet = {{ addModule: () => Promise.resolve() }};
  }}
  resume() {{ return Promise.resolve(); }}
  close() {{ this.state = 'closed'; }}
  setSinkId(id) {{ ctxSinks.push(id); return Promise.resolve(); }}
  createMediaStreamSource() {{ return {{connect() {{}}}}; }}
  createGain() {{
    const g = {{gain: {{value: 1, setTargetAtTime(v) {{ this.value = v; }}}}, connect() {{}}, disconnect() {{}}}};
    desktopGains.push(g);
    return g;
  }}
}}
class FakeWorkletNode {{
  constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }}
  connect() {{}}
}}
const sandbox = {{
  window: null, document: null, navigator: null,
  location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tok123456', search: '', hash: '' }},
  URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
  Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, ArrayBuffer, Math, JSON, Date, Number, String,
  Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
  performance: {{now: () => 0}}, AudioWorkletNode: FakeWorkletNode,
  setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
}};
sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 1024, innerHeight: 768, AudioContext: FakeAudioContext }});
sandbox.window.parent = sandbox.window;
sandbox.document = {{
  body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
  createElement: (tag) => {{
    const el = makeEl(tag);
    if (tag === 'audio') el.setSinkId = (id) => {{ elSinks.push(id); return Promise.resolve(); }};
    return el;
  }},
  createTextNode: (t) => ({{textContent: t}}), addEventListener: () => {{}}, hidden: false,
}};
sandbox.navigator = {{
  userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
  mediaDevices: {{
    getUserMedia: () => Promise.resolve({{ getTracks: () => [{{stop() {{}}}}] }}),
    enumerateDevices: () => Promise.resolve(outputs),
    selectAudioOutput: () => {{ pickerCalls++; return Promise.resolve({{deviceId: 'picked-ext-spk', label: 'External Speaker'}}); }},
  }},
}};
vm.runInNewContext({json.dumps(main_js)}, sandbox);

(async () => {{
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  await new Promise((r) => setImmediate(r));
  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: 'Bob', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});
  // Ringing state must NOT show speaker button
  const ringLabels = els.actions.children.map((b) => b.children.map((c) => c.textContent || '').join(''));
  if (ringLabels.some((l) => l.includes('扬声器'))) throw new Error('Ringing should not show speaker toggle');

  // Answer voice call
  els.actions.children[1].onclick();
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));
  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: 'Bob', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));

  // Desktop voice call stays at unity gain (1.0), not mobile earpiece attenuation
  if (!desktopGains.length || desktopGains[0].gain.value !== 1) {{
    throw new Error('Expected desktop voice call gain=1, got ' + (desktopGains[0] && desktopGains[0].gain.value));
  }}

  // 1) Auto-switches to enumerated built-in speaker ('spk-builtin') without prompting picker
  els.actions.children[1].onclick();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
  if (ctxSinks[ctxSinks.length - 1] !== 'spk-builtin' || pickerCalls !== 0 || desktopGains[0].gain.value !== 1.8) {{
    throw new Error('Expected setSinkId(spk-builtin) & gain=1.8 without picker, got sinks=' + JSON.stringify(ctxSinks) + ', picker=' + pickerCalls + ', gain=' + desktopGains[0].gain.value);
  }}

  // 2) Toggling off switches right back to non-default headset ('hp-usb') and unity gain
  els.actions.children[1].onclick();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
  if (ctxSinks[ctxSinks.length - 1] !== 'hp-usb' || desktopGains[0].gain.value !== 1) {{
    throw new Error('Expected setSinkId(hp-usb) & gain=1 on speaker OFF, got ' + JSON.stringify(ctxSinks) + ', gain=' + desktopGains[0].gain.value);
  }}

  // 3) When enumerateDevices hides outputs (e.g. Firefox), tapping speaker ON invokes selectAudioOutput()
  outputs = [];
  els.actions.children[1].onclick();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
  if (pickerCalls !== 1 || ctxSinks[ctxSinks.length - 1] !== 'picked-ext-spk') {{
    throw new Error('Expected selectAudioOutput fallback to picked-ext-spk, got picker=' + pickerCalls + ', sinks=' + JSON.stringify(ctxSinks));
  }}

  console.log('DESKTOP_SPEAKER_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("DESKTOP_SPEAKER_OK", res.stdout)

    def test_ios_telegram_post_gum_audiocontext_worklet_fallback_and_frozen_time_recovery(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const timers = [];
let nextTimerId = 1;
const docListeners = {{}};
function makeEl(id) {{
  return {{
    id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
    style: {{}}, children: [], listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
    removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    setAttribute() {{}},
    play() {{ return Promise.resolve(); }},
    pause() {{}},
    getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
    getContext() {{ return {{}}; }},
  }};
}}
const els = {{}};
['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
  els[id] = makeEl(id);
}});
els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

const sockets = [];
class FakeWS {{
  constructor(url) {{
    this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = [];
    sockets.push(this);
  }}
  send(d) {{ this.sent.push(d); }}
  close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
}}

// Mirrors iOS WebKit WKWebView behavior:
// 1) Any AudioContext created BEFORE getUserMedia resolves is interrupted when VoiceProcessingIO starts
//    and its resume() outside a fresh tap hangs forever.
// 2) An AudioContext created AFTER getUserMedia resolves (while capturingAudio=true) starts 'running' cleanly.
let capturingAudio = false;
let releaseGum = null;
let freezeNextCtxTime = false;
const contexts = [];
const weakSources = [];
const scriptProcessors = [];

class FakeAudioContext {{
  constructor() {{
    this.sampleRate = 48000;
    this.createdWhileCapturing = capturingAudio;
    this.state = capturingAudio ? 'running' : 'suspended';
    this.currentTime = 0;
    this.frozen = freezeNextCtxTime;
    freezeNextCtxTime = false;
    this.destination = {{isDest: true}};
    this.onstatechange = null;
    this.audioWorklet = {{
      addModule: (url) => {{
        this.workletLoadedUrl = url;
        return Promise.resolve();
      }},
    }};
    contexts.push(this);
  }}
  resume() {{
    if (!this.createdWhileCapturing) {{
      // Interrupted by getUserMedia on iOS: resume() hangs indefinitely!
      return new Promise(() => {{}});
    }}
    if (this.frozen) {{
      return Promise.resolve();
    }}
    this.state = 'running';
    return Promise.resolve();
  }}
  suspend() {{ return Promise.resolve(); }}
  close() {{ this.state = 'closed'; return Promise.resolve(); }}
  createMediaStreamSource(stream) {{
    const src = {{
      stream,
      connectedTo: [],
      connect(n) {{ this.connectedTo.push(n); return n; }},
      disconnect(n) {{
        if (!n) this.connectedTo = [];
        else this.connectedTo = this.connectedTo.filter((x) => x !== n);
      }},
    }};
    weakSources.push(new WeakRef(src));
    return src;
  }}
  createGain() {{
    const g = {{
      gain: {{ value: 1, setValueAtTime(v) {{ this.value = v; }}, linearRampToValueAtTime(v) {{ this.value = v; }}, setTargetAtTime(v) {{ this.value = v; }} }},
      connect(n) {{ return n; }},
      disconnect() {{}},
    }};
    (this.gains = this.gains || []).push(g);
    return g;
  }}
  createDynamicsCompressor() {{
    return {{
      threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}},
      connect(n) {{ return n; }},
      disconnect() {{}},
    }};
  }}
  createScriptProcessor(bufSize, inCh, outCh) {{
    const sp = {{
      bufferSize: bufSize,
      onaudioprocess: null,
      connect(n) {{ this.dest = n; return n; }},
      disconnect() {{ this.dest = null; }},
    }};
    scriptProcessors.push(sp);
    return sp;
  }}
}}

// Stalled WKWebView AudioWorkletNode: receives messages on port, never runs process() in GPUProcess!
class StalledWorkletNode {{
  constructor() {{
    this.port = {{ onmessage: null, postMessage() {{}} }};
  }}
  connect(n) {{ return n; }}
  disconnect() {{}}
}}

const audioSessionLog = [];
const sandbox = {{
  window: null, document: null, navigator: null,
  location: {{
    protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
    pathname: '/wxcall/call/tok123456', search: '', hash: '',
  }},
  URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
  Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, JSON, Date, Number, String,
  Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
  performance: {{now: () => 100}},
  AudioWorkletNode: StalledWorkletNode,
  setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
  clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
  setInterval: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms, interval: true}}); return id; }},
  clearInterval: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
}};
sandbox.window = Object.assign(sandbox, {{
  isSecureContext: true, innerWidth: 390, innerHeight: 844, webkitAudioContext: FakeAudioContext,
}});
sandbox.window.parent = sandbox.window;
sandbox.document = {{
  body: makeEl('body'),
  getElementById: (id) => els[id] || makeEl(id),
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({{textContent: t}}),
  addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
  hidden: false,
}};
sandbox.navigator = {{
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Telegram-iOS',
  audioSession: {{
    _type: 'auto',
    get type() {{ return this._type; }},
    set type(v) {{ this._type = v; audioSessionLog.push(v); }},
  }},
  permissions: {{
    query: () => Promise.resolve({{state: 'granted', onchange: null}}),
  }},
  mediaDevices: {{
    getUserMedia: () => new Promise((resolve) => {{
      // Interrupt any AudioContext that was prematurely created before getUserMedia resolved!
      contexts.forEach((c) => {{ c.state = 'interrupted'; }});
      releaseGum = () => {{
        capturingAudio = true;
        resolve({{
          getTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{ capturingAudio = false; }}}}],
          getAudioTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{ capturingAudio = false; }}}}],
        }});
      }};
    }}),
  }},
}};

vm.runInNewContext({json.dumps(main_js)}, sandbox);

(async () => {{
  const ws = sockets[0];
  ws.readyState = 1;
  await ws.onopen();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: 'Android Caller', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});

  // User taps "接听" while micGranted is already 'granted'
  const ansBtn = els.actions.children[1];
  ansBtn.onclick();
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));

  // 1) Must NOT have sent 'answer' before getUserMedia + AudioContext initialization actually succeeded,
  //    and MUST have unlocked an early AudioContext synchronously inside the iOS tap gesture!
  if (ws.sent.some((s) => typeof s === 'string' && JSON.parse(s).type === 'answer')) {{
    throw new Error('Sent answer prematurely before startAudio finished!');
  }}
  if (contexts.length !== 1) {{
    throw new Error('Expected 1 gesture-unlocked AudioContext inside iOS tap, got ' + contexts.length + '!');
  }}

  // Now iOS finishes starting VoiceProcessingIO and resolves getUserMedia; when the pre-capture context stays
  // wedged in 'interrupted' past the 250ms resume window, startAudio closes it and falls back to a post-gUM context.
  releaseGum();
  for (let round = 0; round < 4; round++) {{
    for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
    const due = timers.filter((t) => !t.interval && t.ms <= 300);
    for (const t of due) {{
      const idx = timers.indexOf(t);
      if (idx >= 0) timers.splice(idx, 1);
      t.fn();
    }}
  }}
  for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r));

  const activeCtx = contexts[contexts.length - 1];
  if (contexts.length !== 2 || contexts[0].state !== 'closed' || activeCtx.state !== 'running') {{
    throw new Error('Expected wedged earlyCtx closed and post-gUM AudioContext running, got ' + JSON.stringify(contexts.map((c) => c.state)));
  }}
  if (typeof global.gc === 'function') global.gc();
  if (!weakSources.length || !weakSources[weakSources.length - 1].deref()) {{
    throw new Error('MediaStreamAudioSourceNode was garbage-collected instead of held strongly!');
  }}
  if (activeCtx.workletLoadedUrl !== '/wxcall/worklet.js') {{
    throw new Error('Expected same-origin /wxcall/worklet.js first, got ' + activeCtx.workletLoadedUrl);
  }}
  if (!ws.sent.some((s) => typeof s === 'string' && JSON.parse(s).type === 'answer')) {{
    throw new Error('Expected answer to be sent once startAudio succeeded');
  }}

  // Server transitions call to active and starts relaying WeChat PCM chunks
  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: 'Android Caller', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});

  function sendWeChatPcm(trackId, samples16) {{
    const buf = new ArrayBuffer(4 + samples16.length * 2);
    new DataView(buf).setUint32(0, trackId, true);
    new Int16Array(buf, 4).set(samples16);
    ws.onmessage({{data: buf}});
  }}
  // Push 200ms of far-end WeChat speech (10 chunks * 320 samples @ 16kHz)
  for (let c = 0; c < 10; c++) {{
    sendWeChatPcm(2, new Int16Array(320).fill(12000));
  }}

  // 2) Advance AudioContext hardware clock, but StalledWorkletNode has 0 ticks -> watchdog hot-swaps to ScriptProcessorNode!
  activeCtx.currentTime = 1.2;
  const watchTimers = timers.filter((t) => t.ms >= 500 && t.ms <= 1500);
  for (const wt of watchTimers) {{
    const idx = timers.indexOf(wt);
    if (idx >= 0 && !wt.interval) timers.splice(idx, 1);
    wt.fn();
  }}
  for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));

  if (scriptProcessors.length !== 1 || typeof scriptProcessors[0].onaudioprocess !== 'function') {{
    throw new Error('Expected automatic ScriptProcessorNode fallback when WKWebView AudioWorklet stalled, got ' + scriptProcessors.length);
  }}

  // Push fresh WeChat speech after fallback (and/or preserved jitter buffer) & run ScriptProcessor callbacks
  for (let c = 0; c < 6; c++) {{
    sendWeChatPcm(2, new Int16Array(320).fill(12000));
  }}
  const sp = scriptProcessors[0];
  let maxOutSample = 0;
  const binBefore = ws.sent.filter((x) => typeof x !== 'string').length;
  for (let k = 0; k < 6; k++) {{
    const inCh = new Float32Array(1024).fill(0.25);
    const outCh = new Float32Array(1024);
    sp.onaudioprocess({{
      inputBuffer: {{ numberOfChannels: 1, getChannelData: () => inCh }},
      outputBuffer: {{ numberOfChannels: 1, getChannelData: () => outCh }},
    }});
    for (let i = 0; i < outCh.length; i++) {{
      if (Math.abs(outCh[i]) > maxOutSample) maxOutSample = Math.abs(outCh[i]);
    }}
  }}
  const binSent = ws.sent.filter((x) => typeof x !== 'string');
  if (!(maxOutSample > 0.2)) {{
    throw new Error('Expected audible far-end WeChat speech in ScriptProcessor output, maxOutSample=' + maxOutSample);
  }}
  if (binSent.length <= binBefore || binSent[binSent.length - 1].byteLength !== 640) {{
    throw new Error('Expected 640-byte (320 Int16) mic PCM frames sent to bridge, got count=' + (binSent.length - binBefore));
  }}
  const diags = ws.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)).filter((m) => m.type === 'diag');
  if (!diags.some((d) => d.engine === 'scriptProcessor')) {{
    throw new Error('Expected diag telemetry reporting scriptProcessor fallback, got ' + JSON.stringify(diags));
  }}

  // 3) Simulate WebKit Bug #263627: AudioContext reports state='running' while currentTime freezes!
  //    Watchdog detects stalled currentTime -> shows SOUND_HINT -> user tap rebuilds a fresh running AudioContext!
  const frozenTime = activeCtx.currentTime;
  activeCtx.frozen = true;
  for (let round = 0; round < 3; round++) {{
    const activeTimers = timers.filter((t) => t.ms >= 500 && t.ms <= 2500);
    for (const t of activeTimers) {{
      if (!t.interval) {{
        const idx = timers.indexOf(t);
        if (idx >= 0) timers.splice(idx, 1);
      }}
      t.fn();
    }}
    await new Promise((r) => setImmediate(r));
  }}
  if (activeCtx.currentTime !== frozenTime) throw new Error('Test setup bug: time moved');
  if (!els.hint.textContent.includes('轻点屏幕')) {{
    throw new Error('Expected SOUND_HINT when ctx.currentTime is frozen while state=running, got: ' + els.hint.textContent);
  }}

  // User taps screen -> rebuilds deadlocked AudioContext on the live mic stream!
  for (const fn of (docListeners.touchend || [])) fn();
  for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r));
  if (contexts.length < 2 || contexts[contexts.length - 1].state !== 'running') {{
    throw new Error('Expected user tap to rebuild frozen AudioContext into running state, got ' + contexts.length);
  }}

  console.log('IOS_TELEGRAM_AUDIO_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run(
            [node, "--expose-gc", "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("IOS_TELEGRAM_AUDIO_OK", res.stdout)

    def test_telegram_android_webview_silent_mic_self_healing_and_stereo_worklet_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');

// Part 1: Verify BridgeIO AudioWorkletProcessor rescues stereo mics with dead Ch0 + active Ch1 and NaN guard
(() => {{
  let ProcCls = null;
  const wSandbox = {{
    sampleRate: 48000,
    AudioWorkletProcessor: class {{
      constructor() {{ this.port = {{ onmessage: null, postMessage(msg) {{ wSandbox.msgs.push(msg); }} }}; }}
    }},
    registerProcessor: (_name, cls) => {{ ProcCls = cls; }},
    Int16Array, Float32Array, Map, Math, Number,
    msgs: [],
  }};
  vm.runInNewContext({json.dumps(worklet)}, wSandbox);
  const proc = new ProcCls({{processorOptions: {{net: 16000, frame: 320, stat: true}}}});
  // 8 quanta * 128 samples @ 48kHz = 1024 samples -> > 320 samples @ 16kHz (1 emitted PCM frame)
  for (let q = 0; q < 8; q++) {{
    const ch0 = new Float32Array(128); // completely silent Ch0!
    const ch1 = new Float32Array(128).fill(0.5);
    if (q === 0) ch1[3] = NaN; // corrupt sample must not poison state
    const out = [new Float32Array(128)];
    proc.process([[ch0, ch1]], [out]);
  }}
  const pcmBuf = wSandbox.msgs.find((m) => m instanceof ArrayBuffer);
  if (!pcmBuf) throw new Error('Expected BridgeIO to emit 320-sample PCM buffer from Ch1');
  const s16 = new Int16Array(pcmBuf);
  let maxAbs = 0;
  for (let i = 0; i < s16.length; i++) maxAbs = Math.max(maxAbs, Math.abs(s16[i]));
  if (maxAbs < 15000) throw new Error('Expected unity-gain Ch1 signal > 15000, got ' + maxAbs);
  // Trigger stat emission on tick 64
  for (let q = 8; q < 64; q++) {{
    proc.process([[new Float32Array(128), new Float32Array(128).fill(0.5)]], [[new Float32Array(128)]]);
  }}
  const statMsg = wSandbox.msgs.filter((m) => m && m.t === 'stat').pop();
  if (!statMsg || statMsg.txNz < 1 || statMsg.inPeak < 15000 || statMsg.txPeak < 15000) {{
    throw new Error('Expected stat telemetry with txNz/inPeak/txPeak, got ' + JSON.stringify(statMsg));
  }}
}})();

// Part 2: Verify Telegram Android Mini App bypasses RTCPeerConnection loopback & post-gUM AudioContext ordering
// Part 3: Verify silent-mic self-healing ladder (Stage 1 bypass_aec -> Stage 2 raw_mic -> Stage 3 hint -> auto-clear)
(async () => {{
  async function runScenario(isTgAndroid) {{
    const timers = [];
    let nextTimerId = 1;
    function makeEl(id) {{
      return {{
        id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
        get innerHTML() {{ return this._html; }},
        set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
        style: {{}}, children: [], listeners: {{}},
        classList: {{ _set: new Set(), add(c) {{ this._set.add(c); }}, remove(c) {{ this._set.delete(c); }}, toggle() {{}}, contains(c) {{ return this._set.has(c); }} }},
        appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
        removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
        addEventListener() {{}}, setAttribute() {{}},
        play() {{ return Promise.resolve(); }}, pause() {{}},
        getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
        getContext() {{ return {{}}; }},
      }};
    }}
    const els = {{}};
    ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{ els[id] = makeEl(id); }});
    const sockets = [], gumCalls = [], contexts = [], worklets = [];
    let pcCreated = 0, oldTrackStopped = 0, releaseInitialGum = null;

    class FakeWS {{
      constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
      send(d) {{ this.sent.push(d); }}
      close() {{ this.readyState = 3; }}
    }}
    class FakeRTCPeerConnection {{
      constructor() {{ pcCreated++; this.iceConnectionState = 'connected'; FakeRTCPeerConnection.peers.push(this); }}
      addTrack(tr) {{ this._tr = tr; }}
      addIceCandidate() {{ return Promise.resolve(); }}
      createOffer() {{ return Promise.resolve({{type: 'offer', sdp: 'v=0\\r\\na=rtpmap:111 opus/48000/2\\r\\na=fmtp:111 useinbandfec=1\\r\\n'}}); }}
      createAnswer() {{ return Promise.resolve({{type: 'answer', sdp: 'v=0\\r\\na=rtpmap:111 opus/48000/2\\r\\na=fmtp:111 useinbandfec=1\\r\\n'}}); }}
      setLocalDescription(d) {{ this.localDescription = d; return Promise.resolve(); }}
      setRemoteDescription(d) {{
        if (d && d.type === 'offer' && this.ontrack) {{
          Promise.resolve().then(() => this.ontrack && this.ontrack({{streams: [{{id: 'lb'}}]}}));
        }}
        return Promise.resolve();
      }}
      close() {{ this.iceConnectionState = 'closed'; }}
    }}
    FakeRTCPeerConnection.peers = [];

    class FakeAudioContext {{
      constructor() {{
        this.state = 'running'; this.currentTime = 0; this.destination = {{isDest: true, connectedFrom: []}};
        this.audioWorklet = {{ addModule: () => Promise.resolve() }};
        contexts.push(this);
      }}
      resume() {{ return Promise.resolve(); }}
      close() {{ this.state = 'closed'; }}
      createMediaStreamSource(s) {{ return {{stream: s, connect() {{}}, disconnect() {{}}}}; }}
      createMediaStreamDestination() {{ return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}}; }}
      createGain() {{
        return {{
          gain: {{value: 1, setTargetAtTime(v) {{ this.value = v; }}}},
          connect(t) {{ if (t && t.isDest) t.connectedFrom.push(this); return t; }},
          disconnect() {{}},
        }};
      }}
    }}
    class FakeWorkletNode {{
      constructor() {{
        this.port = {{ onmessage: null, postMessage() {{}} }};
        worklets.push(this);
      }}
      connect() {{}}
      disconnect() {{}}
    }}

    const sandbox = {{
      window: null, document: null, navigator: null,
      location: {{
        protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
        pathname: '/wxcall/call/tok123456', search: '',
        hash: isTgAndroid ? '#tgWebAppData=query_id%3D1%26user%3D%257B%2522id%2522%253A999%257D' : '',
      }},
      sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
      URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
      Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
      Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
      performance: {{now: () => 0}}, AudioWorkletNode: FakeWorkletNode, RTCPeerConnection: FakeRTCPeerConnection,
      setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
      clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
      setInterval: () => 1, clearInterval: () => {{}},
    }};
    sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 390, innerHeight: 844, AudioContext: FakeAudioContext }});
    sandbox.window.parent = sandbox.window;
    sandbox.document = {{
      body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
      createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
      addEventListener: () => {{}}, hidden: false,
    }};
    sandbox.navigator = {{
      userAgent: isTgAndroid
        ? 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36 Telegram-Android/11.4'
        : 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
      mediaDevices: {{
        enumerateDevices: () => Promise.resolve([]),
        getUserMedia: (c) => {{
          gumCalls.push(c);
          if (gumCalls.length === 1) {{
            return new Promise((resolve) => {{
              releaseInitialGum = () => resolve({{
                getAudioTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{ oldTrackStopped++; }}}}],
                getTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{ oldTrackStopped++; }}}}],
              }});
            }});
          }}
          return Promise.resolve({{
            getAudioTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
            getTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
          }});
        }},
      }},
    }};

    vm.runInNewContext({json.dumps(main_js)}, sandbox);
    const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
    await new Promise((r) => setImmediate(r));
    ws.onmessage({{data: JSON.stringify({{
      type: 'state', phase: 'ringing', title: '微信语音来电', name: 'Peer', status: '🔔 响铃中…',
      mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
    }})}});

    // Tap answer -> must NOT create AudioContext before getUserMedia resolves on ANY platform!
    els.actions.children[1].onclick();
    for (let i = 0; i < 3; i++) await new Promise((r) => setImmediate(r));
    if (contexts.length !== 0) {{
      throw new Error('Created AudioContext before getUserMedia resolved! count=' + contexts.length);
    }}
    releaseInitialGum();
    for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
    if (contexts.length !== 1) throw new Error('Expected post-gUM AudioContext');
    // Verify silent keepAlive (gain=0) connected to ctx.destination
    if (!contexts[0].destination.connectedFrom.some((g) => g.gain.value === 0)) {{
      throw new Error('Expected silent keepAlive GainNode(0) connected to ctx.destination');
    }}

    ws.onmessage({{data: JSON.stringify({{
      type: 'state', phase: 'active', title: '微信语音通话', name: 'Peer', status: '🟢 通话中',
      mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
    }})}});
    for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));

    if (isTgAndroid) {{
      if (pcCreated !== 0) {{
        throw new Error('Telegram Android Mini App WebView must bypass RTCPeerConnection loopback, got pcCreated=' + pcCreated);
      }}
      return;
    }}

    // Desktop scenario: RTCPeerConnection loopback WAS created initially
    if (pcCreated < 2) throw new Error('Expected Desktop voice call to set up loopback AEC initially');

    // Emit 45 all-zero PCM frames from worklet (broken AEC capture)
    const wn = worklets[0];
    for (let f = 0; f < 45; f++) {{
      wn.port.onmessage({{data: new Int16Array(320).buffer}});
    }}
    function fireWatchTick(nextTime) {{
      contexts[0].currentTime = nextTime;
      const wt = timers.find((t) => t.ms >= 500 && t.ms <= 2000);
      if (!wt) throw new Error('Missing audioWatchTimer');
      timers.splice(timers.indexOf(wt), 1);
      wt.fn();
    }}

    // Watch tick 1 -> Stage 1 recovery: bypass_aec + rebind source
    fireWatchTick(1.5);
    for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
    let diags = ws.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)).filter((m) => m.type === 'diag');
    if (!diags.some((d) => d.recovery === 'bypass_aec' && d.aec === false)) {{
      throw new Error('Expected Stage 1 silent-mic recovery=bypass_aec, got ' + JSON.stringify(diags));
    }}

    // Still zero PCM -> Watch tick 2 -> Stage 2 recovery: raw_mic getUserMedia(echoCancellation: false)
    fireWatchTick(3.0);
    for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r));
    if (gumCalls.length < 2 || gumCalls[1].audio.echoCancellation !== false || oldTrackStopped < 1) {{
      throw new Error('Expected Stage 2 raw_mic getUserMedia({{echoCancellation: false}}), got ' + JSON.stringify(gumCalls));
    }}
    diags = ws.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)).filter((m) => m.type === 'diag');
    if (!diags.some((d) => d.recovery === 'raw_mic')) {{
      throw new Error('Expected diag recovery=raw_mic, got ' + JSON.stringify(diags));
    }}

    // Still zero PCM -> Watch tick 3 -> Stage 3 user warning hint
    fireWatchTick(4.5);
    if (!els.hint.textContent.includes('未检测到麦克风')) {{
      throw new Error('Expected user-facing silent-mic hint at Stage 3, got: ' + els.hint.textContent);
    }}

    // Now real non-zero speech arrives on the raw mic stream -> warning auto-clears!
    const liveFrame = new Int16Array(320).fill(4200);
    wn.port.onmessage({{data: liveFrame.buffer}});
    if (els.hint.textContent !== '') {{
      throw new Error('Expected silent-mic hint to clear automatically once speech arrives, got: ' + els.hint.textContent);
    }}
  }}

  await runScenario(true);
  await runScenario(false);
  console.log('SILENT_MIC_RECOVERY_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("SILENT_MIC_RECOVERY_OK", res.stdout)

    def test_ios_telegram_wkwebview_synchronous_gesture_unlocks_audio_without_sound_hint(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const timers = [];
let nextTimerId = 1;
const docListeners = {{}};
function makeEl(id) {{
  return {{
    id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
    style: {{}}, children: [], listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
    removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
    addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
    setAttribute() {{}},
    play() {{ return Promise.resolve(); }},
    pause() {{}},
    getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
    getContext() {{ return {{}}; }},
  }};
}}
const els = {{}};
['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
  els[id] = makeEl(id);
}});
els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

const sockets = [];
class FakeWS {{
  constructor(url) {{
    this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = [];
    sockets.push(this);
  }}
  send(d) {{ this.sent.push(d); }}
  close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
}}

// Mirrors real iOS Telegram Mini App WKWebView (WKAudiovisualMediaTypes requiring user gesture):
// - UserGestureIndicator (`inUserGesture`) is true ONLY synchronously inside a user tap handler.
// - Creating or resuming an AudioContext AFTER `await getUserMedia()` (when `inUserGesture` is false)
//   does NOT lift `RequireUserGestureForAudioRateChange`, even when `capturingAudio` is true!
// - An AudioContext created & resumed synchronously inside the tap lifts the gesture restriction;
//   even if VoiceProcessingIO setup transiently interrupts it during getUserMedia + 150ms settle,
//   resuming it once the hardware route settles succeeds without requiring a second screen tap.
let inUserGesture = false;
let routeSettled = false;
let releaseGum = null;
const contexts = [];

class StrictWKWebViewAudioContext {{
  constructor() {{
    this.sampleRate = 48000;
    this.gestureUnlocked = inUserGesture;
    this.silentBufferStarted = false;
    this.state = inUserGesture ? 'running' : 'suspended';
    this.currentTime = 0;
    this.destination = {{isDest: true}};
    this.onstatechange = null;
    this.audioWorklet = {{ addModule: () => Promise.resolve() }};
    contexts.push(this);
  }}
  createBuffer(ch, len, sr) {{ return {{ch, len, sr}}; }}
  createBufferSource() {{
    const ctx = this;
    return {{
      buffer: null,
      connect() {{}},
      start() {{ if (inUserGesture) {{ ctx.gestureUnlocked = true; ctx.silentBufferStarted = true; }} }},
    }};
  }}
  resume() {{
    if (inUserGesture) {{
      this.gestureUnlocked = true;
    }}
    if (!this.gestureUnlocked) {{
      // Blocked by WKWebView RequireUserGestureForAudioRateChange!
      return Promise.reject(new Error('NotAllowedError: AudioContext was not allowed to start'));
    }}
    if (!routeSettled) {{
      // CoreAudio VoiceProcessingIO route transition still in progress
      return Promise.reject(new Error('InvalidStateError: Cannot resume while audio session is switching'));
    }}
    const changed = this.state !== 'running';
    this.state = 'running';
    if (changed && typeof this.onstatechange === 'function') {{
      Promise.resolve().then(() => this.onstatechange && this.onstatechange());
    }}
    return Promise.resolve();
  }}
  suspend() {{ this.state = 'suspended'; return Promise.resolve(); }}
  close() {{ this.state = 'closed'; return Promise.resolve(); }}
  createMediaStreamSource(stream) {{ return {{stream, connect() {{}}, disconnect() {{}}}}; }}
  createGain() {{
    const g = {{
      gain: {{ value: 1, setValueAtTime(v) {{ this.value = v; }}, linearRampToValueAtTime(v) {{ this.value = v; }}, setTargetAtTime(v) {{ this.value = v; }} }},
      connect(n) {{ return n; }},
      disconnect() {{}},
    }};
    (this.gains = this.gains || []).push(g);
    return g;
  }}
  createDynamicsCompressor() {{
    return {{
      threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}},
      connect(n) {{ return n; }},
      disconnect() {{}},
    }};
  }}
  createScriptProcessor(bufSize) {{
    return {{ bufferSize: bufSize, onaudioprocess: null, connect(n) {{ return n; }}, disconnect() {{}} }};
  }}
}}

class FakeWorkletNode {{
  constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }}
  connect(n) {{ return n; }}
  disconnect() {{}}
}}

const sandbox = {{
  window: null, document: null, navigator: null,
  location: {{
    protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
    pathname: '/wxcall/call/tok123456', search: '',
    hash: '#tgWebAppData=query_id%3D1%26user%3D%257B%2522id%2522%253A999%257D',
  }},
  sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
  URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
  Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, JSON, Date, Number, String,
  Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
  performance: {{now: () => 100}},
  AudioWorkletNode: FakeWorkletNode,
  setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
  clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
  setInterval: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms, interval: true}}); return id; }},
  clearInterval: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
}};
sandbox.window = Object.assign(sandbox, {{
  isSecureContext: true, innerWidth: 390, innerHeight: 844, webkitAudioContext: StrictWKWebViewAudioContext,
}});
sandbox.window.parent = sandbox.window;
sandbox.document = {{
  body: makeEl('body'),
  getElementById: (id) => els[id] || makeEl(id),
  createElement: (tag) => makeEl(tag),
  createTextNode: (t) => ({{textContent: t}}),
  addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
  hidden: false,
}};
sandbox.navigator = {{
  userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
  audioSession: {{ _type: 'auto', get type() {{ return this._type; }}, set type(v) {{ this._type = v; }} }},
  permissions: {{ query: () => Promise.resolve({{state: 'granted', onchange: null}}) }},
  mediaDevices: {{
    getUserMedia: () => new Promise((resolve) => {{
      // VoiceProcessingIO startup transiently interrupts any active AudioContext while initializing
      routeSettled = false;
      contexts.forEach((c) => {{ if (c.state !== 'closed') c.state = 'interrupted'; }});
      releaseGum = () => {{
        resolve({{
          getTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
          getAudioTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
        }});
      }};
    }}),
  }},
}};

vm.runInNewContext({json.dumps(main_js)}, sandbox);

async function flushMicrotasks(n = 8) {{
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
}}

async function fireTimersUpTo(maxMs) {{
  const due = timers.filter((t) => !t.interval && t.ms <= maxMs);
  for (const t of due) {{
    const idx = timers.indexOf(t);
    if (idx >= 0) timers.splice(idx, 1);
    t.fn();
    await flushMicrotasks(4);
  }}
}}

(async () => {{
  const ws = sockets[0];
  ws.readyState = 1;
  await ws.onopen();
  await flushMicrotasks();

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: '宝子', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});

  // User taps "接听": transient user activation is ONLY active synchronously during this tap!
  const ansBtn = els.actions.children[1];
  inUserGesture = true;
  try {{
    for (const fn of (ansBtn.listeners.touchend || [])) fn();
    ansBtn.onclick();
  }} finally {{
    inUserGesture = false;
  }}
  await flushMicrotasks();

  // getUserMedia resolves first while CoreAudio route finishes settling shortly after (e.g. 200ms later)
  releaseGum();
  await flushMicrotasks();
  await fireTimersUpTo(300);
  routeSettled = true;
  await fireTimersUpTo(500);

  // Server enters connecting ("接通中…") just like the user's screenshot
  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'connecting', title: '微信语音来电', name: '宝子', status: '🟡 接通中…',
    mine: true, muted: false, camera: false, videoCall: false, rate: 16000, frame: 320,
  }})}});
  await flushMicrotasks();

  // Fire checkAudio's soundTimer window (up to 1500ms) WITHOUT any extra user screen tap
  await fireTimersUpTo(1500);

  if (els.hint.textContent !== '') {{
    throw new Error('Unexpected error hint on iOS Telegram answer: ' + els.hint.textContent);
  }}
  const liveCtx = contexts.find((c) => c.state === 'running');
  if (!liveCtx || !liveCtx.silentBufferStarted) {{
    throw new Error('Expected gesture-unlocked running AudioContext, got states=' + JSON.stringify(contexts.map((c) => c.state)));
  }}
  if (!liveCtx.gains || !liveCtx.gains.length || liveCtx.gains[0].gain.value !== 0.45) {{
    throw new Error('Expected iOS voice call default earpiece gain=0.45, got ' + (liveCtx.gains && liveCtx.gains[0] && liveCtx.gains[0].gain.value));
  }}
  if (!ws.sent.some((s) => typeof s === 'string' && JSON.parse(s).type === 'answer')) {{
    throw new Error('Expected answer command sent to backend');
  }}

  console.log('IOS_WKWEBVIEW_GESTURE_UNLOCK_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("IOS_WKWEBVIEW_GESTURE_UNLOCK_OK", res.stdout)

    def test_ios_video_call_requests_jpeg_rx_and_async_h264_decoder_error_replays_keyframe(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');

async function runScenario(isIos) {{
  const timers = [];
  let nextTimerId = 1, drawnFrames = 0;
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      width: 0, height: 0, videoWidth: 480, videoHeight: 640, readyState: 4, srcObject: null,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      setAttribute() {{}},
      play() {{ return Promise.resolve(); }},
      pause() {{}},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 133}}; }},
      getContext() {{
        return {{
          save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}},
          drawImage() {{ drawnFrames++; }},
        }};
      }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}
  class FakeAudioContext {{
    constructor() {{
      this.state = 'running'; this.currentTime = 0; this.destination = {{isDest: true}};
      this.audioWorklet = {{ addModule: () => Promise.resolve() }};
    }}
    createBuffer() {{ return {{}}; }}
    createBufferSource() {{ return {{ buffer: null, connect() {{}}, start() {{}} }}; }}
    resume() {{ this.state = 'running'; return Promise.resolve(); }}
    close() {{ this.state = 'closed'; return Promise.resolve(); }}
    createMediaStreamSource() {{ return {{connect() {{}}, disconnect() {{}}}}; }}
    createGain() {{ return {{gain: {{value: 1, setTargetAtTime() {{}}}}, connect() {{}}, disconnect() {{}}}}; }}
    createDynamicsCompressor() {{ return {{threshold: {{}}, knee: {{}}, ratio: {{}}, attack: {{}}, release: {{}}, connect() {{}}, disconnect() {{}}}}; }}
  }}
  class FakeWorkletNode {{
    constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }}
    connect() {{}}
    disconnect() {{}}
  }}
  class FakeVideoEncoder {{
    static isConfigSupported() {{ return Promise.resolve({{supported: true}}); }}
    constructor() {{ this.state = 'unconfigured'; this.encodeQueueSize = 0; }}
    configure() {{ this.state = 'configured'; }}
    encode() {{}}
    close() {{ this.state = 'closed'; }}
  }}

  const attemptedCodecs = [], attemptedDescs = [];
  class AsyncHardwareVideoDecoder {{
    static isConfigSupported() {{ return Promise.resolve({{supported: true}}); }}
    constructor(init) {{ this._out = init.output; this._err = init.error; this.state = 'unconfigured'; this._cfg = null; }}
    configure(cfg) {{
      // Real WebCodecs VideoDecoder NEVER throws synchronously for unsupported profile/level or Annex-B!
      this._cfg = cfg;
      attemptedCodecs.push(cfg.codec);
      attemptedDescs.push(!!cfg.description);
      this.state = 'configured';
    }}
    decode(chunk) {{
      const cfg = this._cfg;
      Promise.resolve().then(() => {{
        if (this.state === 'closed') return;
        // Reject Level 5.1 ('33') AND reject Annex-B without avcC `description` (simulating strict VideoToolbox / mobile hw)
        if (cfg.codec.endsWith('33') || !cfg.description) {{
          this.state = 'closed';
          this._err(new Error('EncodingError: Hardware decoder rejected bitstream'));
          return;
        }}
        this._out({{displayWidth: 480, displayHeight: 640, codedWidth: 480, codedHeight: 640, close() {{}}}});
      }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeEncodedVideoChunk {{
    constructor(init) {{ this.type = init.type; this.timestamp = init.timestamp; this.data = init.data; }}
  }}
  class FakeImage {{
    constructor() {{ this.onload = null; this.onerror = null; this.naturalWidth = 480; this.naturalHeight = 640; }}
    set src(_v) {{ Promise.resolve().then(() => this.onload && this.onload()); }}
  }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tok123456', search: '', hash: '' }},
    URL: {{ createObjectURL: () => 'blob:img', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, Image: FakeImage,
    // Simulate broken/rejected createImageBitmap so JPEG fallback to HTMLImageElement is exercised!
    createImageBitmap: () => Promise.reject(new Error('ImageBitmap decode error')),
    WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, JSON, Date, Number, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 100}},
    VideoEncoder: FakeVideoEncoder, VideoDecoder: AsyncHardwareVideoDecoder, EncodedVideoChunk: FakeEncodedVideoChunk,
    VideoFrame: class {{ close() {{}} }}, AudioWorkletNode: FakeWorkletNode,
    setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
    clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
    setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 390, innerHeight: 844, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: isIos
      ? 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148'
      : 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0.0.0 Mobile Safari/537.36',
    mediaDevices: {{
      getUserMedia: () => Promise.resolve({{ getTracks: () => [{{kind: 'audio', readyState: 'live', enabled: true, stop() {{}}}}], getAudioTracks: () => [{{kind: 'audio', readyState: 'live', enabled: true, stop() {{}}}}] }}),
    }},
  }};

  vm.runInNewContext({json.dumps(main_js)}, sandbox);

  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));

  const authMsg = JSON.parse(ws.sent[0]);
  if (isIos) {{
    if (JSON.stringify(authMsg.videoCaps.receiveCodecs) !== JSON.stringify(['jpeg'])) {{
      throw new Error('iOS must negotiate receiveCodecs=[jpeg] so server transcodes Vcodec1/H.265/H.264, got ' + JSON.stringify(authMsg.videoCaps));
    }}
    if (JSON.stringify(authMsg.videoCaps.sendCodecs) !== JSON.stringify(['h264', 'jpeg'])) {{
      throw new Error('iOS must preserve outgoing sendCodecs=[h264, jpeg], got ' + JSON.stringify(authMsg.videoCaps));
    }}
  }} else {{
    if (JSON.stringify(authMsg.videoCaps.receiveCodecs) !== JSON.stringify(['h264', 'jpeg'])) {{
      throw new Error('Non-iOS should advertise receiveCodecs=[h264, jpeg], got ' + JSON.stringify(authMsg.videoCaps));
    }}
  }}

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    rate: 16000, frame: 320,
    videoTracks: [{{id: 65538, codec: isIos ? 'jpeg' : 'h264', participantId: 'wxid_alice', name: 'Alice', active: true}}],
    participants: [],
  }})}});

  function wxv1Frame(trackId, kind, flags, ts, payloadBytes) {{
    const out = new Uint8Array(20 + payloadBytes.length);
    out.set([0x57, 0x58, 0x56, 0x31, kind, flags, 0, 0], 0);
    const dv = new DataView(out.buffer);
    dv.setUint32(8, trackId, false);
    dv.setUint32(16, ts, false);
    out.set(payloadBytes, 20);
    return out.buffer;
  }}

  if (isIos) {{
    // Incoming JPEG frame renders via HTMLImageElement fallback even when createImageBitmap rejects!
    ws.onmessage({{data: wxv1Frame(65538, 4, 0x01, 20000, [0xff, 0xd8, 0xff, 0xd9])}});
    for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
    if (drawnFrames < 1 || els.stage.hidden || !els.stage.children[0].classList.contains('has-frame')) {{
      throw new Error('Expected incoming JPEG frame drawn on iOS stage canvas, drawnFrames=' + drawnFrames);
    }}
  }} else {{
    // Single incoming Vcodec1->H.264 Level 5.1 Annex-B keyframe (SPS + PPS + IDR):
    // Async VideoDecoder error on avc1.4d4033 and Annex-B must replay cached keyframe with avcC description & render!
    const annexBKeyframe = [
      0, 0, 0, 1, 0x09, 0xf0,
      0, 0, 0, 1, 0x67, 0x4d, 0x40, 0x33, 0x9a, 0x74,
      0, 0, 0, 1, 0x68, 0xee, 0x3c, 0x80,
      0, 0, 0, 1, 0x65, 0x88, 0x84, 0x21,
    ];
    ws.onmessage({{data: wxv1Frame(65538, 3, 0x05, 40000, annexBKeyframe)}});
    for (let i = 0; i < 25; i++) await new Promise((r) => setImmediate(r));
    if (drawnFrames < 1 || !els.stage.children[0].classList.contains('has-frame') || !attemptedDescs.includes(true)) {{
      throw new Error('Expected async H.264 error fallback + AVCC description retry to render single keyframe, drawn=' + drawnFrames + ', codecs=' + JSON.stringify(attemptedCodecs) + ', descs=' + JSON.stringify(attemptedDescs));
    }}
  }}
}}

(async () => {{
  await runScenario(true);
  await runScenario(false);
  console.log('IOS_JPEG_AND_ASYNC_H264_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("IOS_JPEG_AND_ASYNC_H264_OK", res.stdout)

    def test_ios_video_answer_single_gum_and_muted_mic_reacquires_before_boosted_raw_fallback(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');

// Part 1: worklet makeup gain lifts a quiet raw mic and bends loud peaks instead of hard clipping
(() => {{
  let ProcCls = null;
  const wSandbox = {{
    sampleRate: 48000,
    AudioWorkletProcessor: class {{
      constructor() {{ this.port = {{ onmessage: null, postMessage(msg) {{ wSandbox.msgs.push(msg); }} }}; }}
    }},
    registerProcessor: (_name, cls) => {{ ProcCls = cls; }},
    Int16Array, Float32Array, Map, Math, Number,
    msgs: [],
  }};
  vm.runInNewContext({json.dumps(worklet)}, wSandbox);
  function peakFor(level, gain) {{
    wSandbox.msgs = [];
    const proc = new ProcCls({{processorOptions: {{net: 16000, frame: 320, stat: false}}}});
    if (gain) proc.port.onmessage({{data: {{t: 'gain', v: gain}}}});
    for (let q = 0; q < 8; q++) proc.process([[new Float32Array(128).fill(level)]], [[new Float32Array(128)]]);
    const buf = wSandbox.msgs.find((m) => m instanceof ArrayBuffer);
    if (!buf) throw new Error('no PCM frame emitted');
    const s16 = new Int16Array(buf);
    return Math.max(...Array.from(s16, (v) => Math.abs(v)));
  }}
  const quiet = peakFor(0.02, 0), boosted = peakFor(0.02, 4), loud = peakFor(0.4, 4);
  if (Math.abs(boosted - quiet * 4) > 8) throw new Error('Expected x4 makeup gain, got ' + quiet + ' -> ' + boosted);
  if (loud >= 32767 || loud < 26000) throw new Error('Expected soft-clipped loud peak below full scale, got ' + loud);
  if (peakFor(0.02, 99) !== quiet) throw new Error('Out-of-range gain must fall back to unity');
}})();

(async () => {{
  const timers = [];
  let nextTimerId = 1;
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{ _set: new Set(), add(c) {{ this._set.add(c); }}, remove(c) {{ this._set.delete(c); }}, toggle() {{}}, contains(c) {{ return this._set.has(c); }} }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener() {{}}, setAttribute() {{}}, removeAttribute() {{}},
      play() {{ return Promise.resolve(); }}, pause() {{}},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
      getContext() {{ return null; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{ els[id] = makeEl(id); }});
  const sockets = [], gumCalls = [], contexts = [], worklets = [], tracks = [];

  class FakeWS {{
    constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}
  class FakeAudioContext {{
    constructor() {{
      this.state = 'running'; this.currentTime = 0; this.sampleRate = 44100; this.destination = {{}};
      this.audioWorklet = {{ addModule: () => Promise.resolve() }};
      contexts.push(this);
    }}
    resume() {{ return Promise.resolve(); }}
    close() {{ this.state = 'closed'; }}
    createBuffer() {{ return {{}}; }}
    createBufferSource() {{ return {{connect() {{}}, start() {{}}}}; }}
    createMediaStreamSource(s) {{ return {{stream: s, connect() {{}}, disconnect() {{}}}}; }}
    createGain() {{ return {{gain: {{value: 1, setTargetAtTime(v) {{ this.value = v; }}}}, connect() {{}}, disconnect() {{}}}}; }}
  }}
  class FakeWorkletNode {{
    constructor() {{ this.msgs = []; const self = this; this.port = {{ onmessage: null, postMessage(m) {{ self.msgs.push(m); }} }}; worklets.push(this); }}
    connect() {{}}
    disconnect() {{}}
  }}
  function makeTrack(kind, muted) {{
    const t = {{kind, readyState: 'live', muted, enabled: true, stopped: false, listeners: {{}},
      stop() {{ this.stopped = true; }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }}}};
    tracks.push(t);
    return t;
  }}
  class FakeMediaStream {{
    constructor(list) {{ this._t = list.slice(); }}
    getTracks() {{ return this._t.slice(); }}
    getAudioTracks() {{ return this._t.filter((t) => t.kind === 'audio'); }}
    getVideoTracks() {{ return this._t.filter((t) => t.kind === 'video'); }}
  }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
      pathname: '/wxcall/call/tok123456', search: '', hash: '' }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 0}}, AudioWorkletNode: FakeWorkletNode, MediaStream: FakeMediaStream,
    setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
    clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
    setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 390, innerHeight: 844, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
    mediaDevices: {{
      enumerateDevices: () => Promise.resolve([]),
      // iOS mutes every processed (voice-processing) capture in this scenario; only the raw one delivers.
      getUserMedia: (c) => {{
        gumCalls.push(c);
        const list = [];
        if (c.audio) list.push(makeTrack('audio', c.audio.echoCancellation !== false));
        if (c.video) list.push(makeTrack('video', false));
        return Promise.resolve(new FakeMediaStream(list));
      }},
    }},
  }};

  vm.runInNewContext({json.dumps(main_js)}, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  await new Promise((r) => setImmediate(r));
  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Peer', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true, rate: 16000, frame: 320,
  }})}});

  els.actions.children[1].onclick();
  for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r));

  // 1) One getUserMedia for mic + camera, split so the camera stream holds only the video track
  if (gumCalls.length !== 1 || !gumCalls[0].audio || !gumCalls[0].video || gumCalls[0].audio.echoCancellation !== true) {{
    throw new Error('Expected a single combined audio+video getUserMedia on iOS, got ' + JSON.stringify(gumCalls));
  }}
  const cam = els.selfVideo.srcObject;
  if (!cam || cam.getVideoTracks().length !== 1 || cam.getAudioTracks().length !== 0) {{
    throw new Error('Expected the self-view stream to hold only the camera track');
  }}
  const sent = () => ws.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s));
  const answer = sent().find((m) => m.type === 'answer');
  if (!answer || answer.cameraEnabled !== true) throw new Error('Expected answer with cameraEnabled, got ' + JSON.stringify(sent()));

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Peer', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true, rate: 16000, frame: 320,
  }})}});
  for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r));

  // 2) The muted event is reported with the capture mode and camera state
  const mic0 = tracks[0];
  mic0.listeners.mute.forEach((fn) => fn());
  const mutedDiag = sent().find((m) => m.type === 'diag' && m.err === 'mic_track_muted');
  if (!mutedDiag || mutedDiag.gum !== 'combined' || mutedDiag.cam !== true || mutedDiag.trackMuted !== true) {{
    throw new Error('Expected mic_track_muted diag with gum=combined cam=true, got ' + JSON.stringify(mutedDiag));
  }}

  const wn = worklets[0];
  for (let f = 0; f < 45; f++) wn.port.onmessage({{data: new Int16Array(320).buffer}});
  let t = 1;
  async function fireWatchTick() {{
    contexts[contexts.length - 1].currentTime = (t += 1.5);
    const wt = timers.find((x) => x.ms === 900 || x.ms === 1500);
    if (!wt) throw new Error('Missing audioWatchTimer');
    timers.splice(timers.indexOf(wt), 1);
    wt.fn();
    for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  }}

  await fireWatchTick();  // stage 0: rebind
  await fireWatchTick();  // stage 1: muted track -> processed re-acquire
  if (gumCalls.length !== 2 || gumCalls[1].video || gumCalls[1].audio.echoCancellation !== true) {{
    throw new Error('Expected a processed (echoCancellation) mic re-acquire first, got ' + JSON.stringify(gumCalls));
  }}
  if (!mic0.stopped || tracks[1].stopped) throw new Error('Expected the old mic stopped and the camera kept');
  if (!sent().some((m) => m.type === 'diag' && m.recovery === 'reacquire')) throw new Error('Expected recovery=reacquire diag');
  if (wn.msgs.some((m) => m && m.t === 'gain' && m.v !== 1)) throw new Error('No makeup gain on a processed mic');

  await fireWatchTick();  // still muted -> raw fallback with makeup gain
  if (gumCalls.length !== 3 || gumCalls[2].audio.echoCancellation !== false) {{
    throw new Error('Expected raw getUserMedia after the re-acquired track stayed muted, got ' + JSON.stringify(gumCalls));
  }}
  const lastGain = wn.msgs.filter((m) => m && m.t === 'gain').pop();
  if (!lastGain || lastGain.v !== 4) throw new Error('Expected x4 makeup gain on the raw iOS mic, got ' + JSON.stringify(lastGain));
  if (tracks[1].stopped) throw new Error('Mic recovery must never stop the camera track');
  console.log('IOS_COMBINED_GUM_MIC_RECOVERY_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("IOS_COMBINED_GUM_MIC_RECOVERY_OK", res.stdout)

    def test_call_html_visibility_sync_and_hidden_frame_guard(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
(async () => {{
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false, width: 0, height: 0,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{ _set: new Set(), add(c) {{ this._set.add(c); }}, remove(c) {{ this._set.delete(c); }}, toggle() {{}}, contains(c) {{ return this._set.has(c); }} }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener() {{}}, setAttribute() {{}}, removeAttribute() {{}},
      play() {{ return Promise.resolve(); }}, pause() {{}},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
      getContext() {{ return {{save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}}}}; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{ els[id] = makeEl(id); }});
  const sockets = [], docListeners = {{}}, winListeners = {{}}, decodedChunks = [];

  class FakeWS {{
    constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}
  class FakeVideoDecoder {{
    static isConfigSupported() {{ return Promise.resolve({{supported: true}}); }}
    constructor(init) {{ this.state = 'unconfigured'; this.output = init.output; this.error = init.error; }}
    configure() {{ this.state = 'configured'; }}
    decode(chunk) {{
      decodedChunks.push(chunk);
      this.output({{displayWidth: 320, displayHeight: 240, close() {{}}}});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeEncodedVideoChunk {{
    constructor(init) {{ this.type = init.type; this.timestamp = init.timestamp; this.data = init.data; }}
  }}

  const sandbox = {{
    window: null, document: null, navigator: {{ userAgent: 'Mozilla/5.0 (Linux; Android 14) Chrome/131.0', mediaDevices: {{}} }},
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
      pathname: '/wxcall/call/tokvis123', search: '', hash: '' }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, VideoDecoder: FakeVideoDecoder, EncodedVideoChunk: FakeEncodedVideoChunk,
    DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 0}},
    setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{
    isSecureContext: true, innerWidth: 390, innerHeight: 844,
    addEventListener: (ev, fn) => {{ (winListeners[ev] = winListeners[ev] || []).push(fn); }},
  }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
    hidden: false,
  }};

  function packWxv1(trackId, kind, flags, payload) {{
    const out = new Uint8Array(20 + payload.length);
    out[0] = 0x57; out[1] = 0x58; out[2] = 0x56; out[3] = 0x31;
    out[4] = kind; out[5] = flags;
    const dv = new DataView(out.buffer);
    dv.setUint32(8, trackId, false);
    out.set(payload, 20);
    return out.buffer;
  }}

  vm.runInNewContext({json.dumps(main_js)}, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  await new Promise((r) => setImmediate(r));
  const sentJson = () => ws.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s));

  const auth = sentJson().find((m) => m.type === 'auth');
  if (!auth || auth.visible !== true) throw new Error('Expected auth.visible=true, got ' + JSON.stringify(auth));

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: false, watching: true, elapsed: 2, videoCall: true, videoEnabled: true,
    videoTracks: [{{id: 65538, codec: 'h264', name: 'Alice', active: true, watching: true}}],
  }})}});

  // Visible keyframe + delta decode normally
  const idr = new Uint8Array([0, 0, 0, 1, 0x67, 0x42, 0x00, 0x1e, 0, 0, 0, 1, 0x68, 0xce, 0x3c, 0x80, 0, 0, 0, 1, 0x65, 0x88]);
  const delta = new Uint8Array([0, 0, 0, 1, 0x41, 0x9a]);
  ws.onmessage({{data: packWxv1(65538, 3, 1, idr)}});
  ws.onmessage({{data: packWxv1(65538, 3, 0, delta)}});
  if (decodedChunks.length !== 2) throw new Error('Expected 2 decoded chunks while visible, got ' + decodedChunks.length);

  // Hide document -> sends watch(enabled=false, visibility=true) once, skips background decoding, marks awaitingKf
  sandbox.document.hidden = true;
  docListeners.visibilitychange.forEach((fn) => fn());
  docListeners.visibilitychange.forEach((fn) => fn());  // duplicate firing debounced
  const watchOff = sentJson().filter((m) => m.type === 'watch');
  if (watchOff.length !== 1 || watchOff[0].enabled !== false || watchOff[0].visibility !== true) {{
    throw new Error('Expected single watch(false) on hide, got ' + JSON.stringify(watchOff));
  }}
  ws.onmessage({{data: packWxv1(65538, 3, 0, delta)}});
  if (decodedChunks.length !== 2) throw new Error('Hidden page must skip decoding in-flight frames');

  // Show document again -> sends watch(enabled=true, visibility=true), ignores delta before keyframe, resumes on keyframe
  sandbox.document.hidden = false;
  winListeners.pageshow.forEach((fn) => fn());
  const watchAll = sentJson().filter((m) => m.type === 'watch');
  if (watchAll.length !== 2 || watchAll[1].enabled !== true || watchAll[1].visibility !== true) {{
    throw new Error('Expected watch(true) on show, got ' + JSON.stringify(watchAll));
  }}
  ws.onmessage({{data: packWxv1(65538, 3, 0, delta)}});
  if (decodedChunks.length !== 2) throw new Error('Delta before resumed keyframe must be dropped');
  ws.onmessage({{data: packWxv1(65538, 3, 1, new Uint8Array([0, 0, 0, 1, 0x65, 0x88]))}});
  if (decodedChunks.length !== 3) throw new Error('Bare IDR keyframe after resume must decode cleanly');
  console.log('VISIBILITY_WATCH_SYNC_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("VISIBILITY_WATCH_SYNC_OK", res.stdout)

    def test_h264_mid_call_size_and_rotation_sps_reconfigures_decoder(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');

function makeClassList(el) {{
  const set = new Set();
  return {{
    add: (...cs) => cs.forEach((c) => set.add(c)),
    remove: (...cs) => cs.forEach((c) => set.delete(c)),
    toggle: (c, f) => {{ const on = f === undefined ? !set.has(c) : !!f; if (on) set.add(c); else set.delete(c); return on; }},
    contains: (c) => set.has(c),
  }};
}}

async function runCase(mode) {{
  const els = {{}};
  const sockets = [];
  const configureCalls = [];
  let drawnDims = [];

  function makeEl(tag) {{
    const el = {{
      tagName: (tag || 'div').toUpperCase(), id: '', className: '', textContent: '', innerHTML: '',
      hidden: false, disabled: false, style: {{}}, children: [], parentNode: null, width: 0, height: 0,
      addEventListener: () => {{}}, setAttribute: () => {{}}, removeAttribute: () => {{}},
      appendChild(ch) {{ ch.parentNode = el; el.children.push(ch); return ch; }},
      removeChild(ch) {{ const i = el.children.indexOf(ch); if (i >= 0) el.children.splice(i, 1); ch.parentNode = null; return ch; }},
      getContext: () => ({{
        save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}},
        drawImage() {{ drawnDims.push([el.width, el.height]); }},
      }}),
    }};
    el.classList = makeClassList(el);
    return el;
  }}
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id === 'selfVideo' ? 'video' : 'div'); els[id].id = id;
  }});

  class FakeWS {{
    static OPEN = 1;
    constructor(url) {{ this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}

  // SPS marker byte at desc[14] (last byte of our synthetic 7-byte SPS): 0x20 -> 320x176, 0x40 -> 640x352
  function dimsFromSpsByte(b) {{
    return b === 0x40 ? [640, 352] : [320, 176];
  }}

  class StrictAvccVideoDecoder {{
    static isConfigSupported(cfg) {{ return Promise.resolve({{supported: true, config: cfg}}); }}
    constructor(init) {{ this._out = init.output; this._err = init.error; this.state = 'unconfigured'; this._cfg = null; this._spsMarker = 0; }}
    configure(cfg) {{
      this._cfg = cfg;
      this._spsMarker = cfg.description ? cfg.description[8 + 6] : 0;
      configureCalls.push({{codec: cfg.codec, hasDesc: !!cfg.description, spsMarker: this._spsMarker}});
      this.state = 'configured';
    }}
    decode(chunk) {{
      const cfg = this._cfg;
      const spsMarker = this._spsMarker;
      const sliceMarker = chunk.data[chunk.data.byteLength - 1];
      Promise.resolve().then(() => {{
        if (this.state === 'closed') return;
        if (mode === 'avcc') {{
          if (cfg.codec.endsWith('33') || !cfg.description || spsMarker !== sliceMarker) {{
            this.state = 'closed';
            this._err(new Error('EncodingError: AVCC parameter set mismatch'));
            return;
          }}
        }} else {{
          // Annex-B works at 320 wide (0x20), but hardware rejects mid-stream jump to 640 wide (0x40) unless AVCC description is supplied
          if (sliceMarker === 0x40 && !cfg.description) {{
            this.state = 'closed';
            this._err(new Error('EncodingError: Mid-stream Annex-B resize unsupported'));
            return;
          }}
          if (cfg.codec.endsWith('33') && cfg.description) {{
            this.state = 'closed';
            this._err(new Error('EncodingError: Level 5.1 rejected'));
            return;
          }}
        }}
        const [w, h] = dimsFromSpsByte(sliceMarker);
        this._out({{displayWidth: w, displayHeight: h, codedWidth: w, codedHeight: h, close() {{}}}});
      }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeEncodedVideoChunk {{
    constructor(init) {{ this.type = init.type; this.timestamp = init.timestamp; this.data = init.data; }}
  }}

  const sandbox = {{
    window: null, document: null,
    navigator: {{ userAgent: 'Mozilla/5.0 (Linux; Android 14) Chrome/131.0', mediaDevices: {{}} }},
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
      pathname: '/wxcall/call/tokresize1', search: '', hash: '' }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, VideoDecoder: StrictAvccVideoDecoder, EncodedVideoChunk: FakeEncodedVideoChunk,
    DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 0}},
    setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 390, innerHeight: 844, addEventListener: () => {{}} }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};

  function wxv1Frame(trackId, kind, flags, ts, payloadBytes) {{
    const out = new Uint8Array(20 + payloadBytes.length);
    out.set([0x57, 0x58, 0x56, 0x31, kind, flags, 0, 0], 0);
    const dv = new DataView(out.buffer);
    dv.setUint32(8, trackId, false);
    dv.setUint32(16, ts, false);
    out.set(payloadBytes, 20);
    return out.buffer;
  }}

  vm.runInNewContext({json.dumps(main_js)}, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));

  ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: false, watching: true, elapsed: 2, videoCall: true, videoEnabled: true,
    videoTracks: [{{id: 65538, codec: 'h264', name: 'Alice', active: true, watching: true}}],
  }})}});

  // Same avc1.4d4033 profile/level header on both keyframes (matching Vcodec1Converter), differing in SPS body (0x20 vs 0x40)
  const kf320 = [
    0, 0, 0, 1, 0x67, 0x4d, 0x40, 0x33, 0x9a, 0x74, 0x20,
    0, 0, 0, 1, 0x68, 0xee, 0x3c, 0x80,
    0, 0, 0, 1, 0x65, 0x88, 0x20,
  ];
  const kf640 = [
    0, 0, 0, 1, 0x67, 0x4d, 0x40, 0x33, 0x9a, 0x74, 0x40,
    0, 0, 0, 1, 0x68, 0xee, 0x3c, 0x80,
    0, 0, 0, 1, 0x65, 0x88, 0x40,
  ];

  // 1) Initial 320x176 rotated 90 deg CW (flags = 0x05 -> canvas 176x320)
  ws.onmessage({{data: wxv1Frame(65538, 3, 0x05, 10000, kf320)}});
  for (let i = 0; i < 25; i++) await new Promise((r) => setImmediate(r));
  if (drawnDims.length !== 1 || drawnDims[0][0] !== 176 || drawnDims[0][1] !== 320) {{
    throw new Error(mode + ': expected initial 176x320 draw, got ' + JSON.stringify(drawnDims));
  }}

  // 2) Periodic keyframe with identical SPS/PPS must NOT reconfigure the decoder
  const cfgCountAfterFirst = configureCalls.length;
  ws.onmessage({{data: wxv1Frame(65538, 3, 0x05, 20000, kf320)}});
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
  if (configureCalls.length !== cfgCountAfterFirst || drawnDims.length !== 2) {{
    throw new Error(mode + ': identical SPS keyframe should decode without reconfigure, cfgCalls=' + configureCalls.length + ' vs ' + cfgCountAfterFirst);
  }}

  // 3) Mid-call jump to 640x352 unrotated (flags = 0x01 -> canvas 640x352) with same avc1.4d4033 prefix
  ws.onmessage({{data: wxv1Frame(65538, 3, 0x01, 30000, kf640)}});
  for (let i = 0; i < 25; i++) await new Promise((r) => setImmediate(r));
  const last = drawnDims[drawnDims.length - 1];
  if (drawnDims.length !== 3 || !last || last[0] !== 640 || last[1] !== 352) {{
    throw new Error(mode + ': expected mid-call 640x352 draw without dropping keyframe, got ' + JSON.stringify(drawnDims));
  }}
}}

(async () => {{
  await runCase('avcc');
  await runCase('annexb_fallback');
  console.log('H264_MID_CALL_RESIZE_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("H264_MID_CALL_RESIZE_OK", res.stdout)

    def test_call_html_hd_1080p_h264_probing_camera_encoding_and_fallback_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const MAIN_JS = {json.dumps(main_js)};

async function runScenario(opts) {{
  const timers = [];
  let nextTimerId = 1;
  const gumCalls = [];
  const encoderConfigs = [];
  const sentBinary = [];
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      videoWidth: opts.camW || 1920, videoHeight: opts.camH || 1080, readyState: 4, srcObject: null,
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      play() {{ return Promise.resolve(); }},
      getBoundingClientRect() {{ return {{left: 200, top: 70, width: 100, height: 133}}; }},
      getContext() {{ return {{ save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}} }}; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor(url) {{ this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); if (typeof d !== 'string') sentBinary.push(d); }}
    close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
  }}
  class FakeVideoEncoder {{
    static isConfigSupported(cfg) {{
      const ok = opts.supportedEncCodecs.includes(cfg.codec) && cfg.width <= opts.maxEncW && cfg.height <= opts.maxEncH;
      return Promise.resolve({{supported: ok}});
    }}
    constructor(init) {{ this._out = init.output; this.state = 'unconfigured'; this.encodeQueueSize = 0; }}
    configure(cfg) {{
      if (opts.failConfigureTall1080 && cfg.width === 1080 && cfg.height === 1920) {{
        throw new Error('tall 1080p rejected by driver');
      }}
      encoderConfigs.push(cfg);
      this.state = 'configured';
    }}
    encode(vf, o) {{
      const payload = new Uint8Array([0, 0, 0, 1, o && o.keyFrame ? 0x65 : 0x41]);
      this._out({{ type: o && o.keyFrame ? 'key' : 'delta', timestamp: vf.timestamp || 1000, byteLength: payload.byteLength, copyTo: (dst) => dst.set(payload) }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeVideoFrame {{ constructor(src, o) {{ this.timestamp = (o && o.timestamp) || 0; }} close() {{}} }}
  class FakeAudioContext {{
    constructor() {{ this.state = 'running'; this.currentTime = 0; this.destination = {{}}; this.audioWorklet = {{ addModule: () => Promise.resolve() }}; }}
    resume() {{ return Promise.resolve(); }}
    close() {{ this.state = 'closed'; }}
    createMediaStreamSource() {{ return {{connect() {{}}}}; }}
    createMediaStreamDestination() {{ return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}}; }}
    createGain() {{ return {{gain: {{value: 1, setValueAtTime() {{}}, linearRampToValueAtTime() {{}}, setTargetAtTime() {{}}}}, connect() {{}}, disconnect() {{}}}}; }}
    createDynamicsCompressor() {{ return {{threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}}, connect() {{}}, disconnect() {{}}}}; }}
  }}
  class FakeWorkletNode {{ constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }} connect() {{}} }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tok123456', search: '', hash: '' }},
    URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, ArrayBuffer, Math, JSON, Date, Number, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 100}},
    VideoEncoder: FakeVideoEncoder, VideoFrame: FakeVideoFrame, AudioWorkletNode: FakeWorkletNode,
    setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
    clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
    setInterval: () => nextTimerId++, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 1280, innerHeight: 800, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
    mediaDevices: {{
      getUserMedia: (c) => {{
        gumCalls.push(c);
        return Promise.resolve({{ getTracks: () => [{{kind: c.video ? 'video' : 'audio', stop() {{}}}}], getVideoTracks: () => [{{applyConstraints() {{ return Promise.resolve(); }}, stop() {{}}}}] }});
      }},
    }},
  }};

  vm.runInNewContext(MAIN_JS, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const auth = JSON.parse(ws.sent[0]);
  return {{ ws, els, timers, gumCalls, encoderConfigs, sentBinary, auth }};
}}

(async () => {{
  // 1) Full 1080p HD direct call: Level 4.0 codec, 1920x1080 camera, rotated 1080x1920 encode @ 3375 kbps, 120KB buffer passes
  const s1 = await runScenario({{
    supportedEncCodecs: ['avc1.420028', 'avc1.42001f', 'avc1.42001e'],
    maxEncW: 1920, maxEncH: 1080, camW: 1920, camH: 1080,
  }});
  if (s1.auth.videoCaps.maxWidth !== 1920 || s1.auth.videoCaps.maxHeight !== 1080) {{
    throw new Error('Expected 1920x1080 videoCaps, got ' + JSON.stringify(s1.auth.videoCaps));
  }}
  s1.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  s1.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const vidGum = s1.gumCalls.find((c) => c && c.video);
  if (!vidGum || vidGum.video.width.ideal !== 1920 || vidGum.video.height.ideal !== 1080) {{
    throw new Error('Expected 1920x1080 ideal camera constraints, got ' + JSON.stringify(vidGum));
  }}
  s1.ws.bufferedAmount = 120000;  // 120 KB (> SD 48 KB limit, < HD 256 KB limit)
  s1.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 15, bitrateKbps: 3375, active: true}},
    videoTracks: [], participants: [],
  }})}});
  const capT = s1.timers.find((x) => x.ms <= 100);
  if (!capT) throw new Error('Expected capture timer');
  capT.fn();
  if (!s1.encoderConfigs.length) throw new Error('Expected encoder configure');
  const cfg1 = s1.encoderConfigs[0];
  if (cfg1.codec !== 'avc1.420028' || cfg1.width !== 1080 || cfg1.height !== 1920 || cfg1.bitrate !== 3375000) {{
    throw new Error('Expected 1080p Level 4.0 rotated encode cfg, got ' + JSON.stringify(cfg1));
  }}
  if (s1.sentBinary.length !== 1) {{
    throw new Error('Expected HD frame to send at 120KB bufferedAmount, sent=' + s1.sentBinary.length);
  }}

  // 2) Portrait 1080x1920 mobile camera encodes as 1920x1080
  s1.els.selfVideo.videoWidth = 1080; s1.els.selfVideo.videoHeight = 1920;
  const capT2 = s1.timers[s1.timers.length - 1];
  capT2.fn();
  const cfg2 = s1.encoderConfigs[s1.encoderConfigs.length - 1];
  if (cfg2.codec !== 'avc1.420028' || cfg2.width !== 1920 || cfg2.height !== 1080) {{
    throw new Error('Expected portrait 1080x1920 -> 1920x1080 rotated encode cfg, got ' + JSON.stringify(cfg2));
  }}

  // 3) Hardware encoder rejecting tall 1080x1920 steps down cleanly to 720p Level 3.1 (720x1280)
  const s2 = await runScenario({{
    supportedEncCodecs: ['avc1.420028', 'avc1.42001f', 'avc1.42001e'],
    maxEncW: 1920, maxEncH: 1080, camW: 1920, camH: 1080, failConfigureTall1080: true,
  }});
  s2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  s2.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  s2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 15, bitrateKbps: 3375, active: true}},
    videoTracks: [], participants: [],
  }})}});
  // Tick 1 fails 1080x1920 and steps cap down; Tick 2 encodes at 720x1280 with Level 3.1
  for (let step = 0; step < 2; step++) {{
    const t = s2.timers.find((x) => x.ms <= 100);
    s2.timers.splice(s2.timers.indexOf(t), 1);
    t.fn();
  }}
  if (!s2.encoderConfigs.length || s2.encoderConfigs[0].width !== 720 || s2.encoderConfigs[0].height !== 1280 || s2.encoderConfigs[0].codec !== 'avc1.42001f') {{
    throw new Error('Expected step-down to 720x1280 avc1.42001f, got ' + JSON.stringify(s2.encoderConfigs));
  }}

  // 4) Level 3.1-only browser advertises 1280x720
  const s3 = await runScenario({{
    supportedEncCodecs: ['avc1.42001f', 'avc1.42001e'],
    maxEncW: 1280, maxEncH: 720, camW: 1280, camH: 720,
  }});
  if (s3.auth.videoCaps.maxWidth !== 1280 || s3.auth.videoCaps.maxHeight !== 720) {{
    throw new Error('Expected 1280x720 videoCaps for Level 3.1 browser, got ' + JSON.stringify(s3.auth.videoCaps));
  }}

  // 5) Conference call keeps camera constraints at SD 640x480 even on 1080p-capable browser
  const s4 = await runScenario({{
    supportedEncCodecs: ['avc1.420028', 'avc1.42001f', 'avc1.42001e'],
    maxEncW: 1920, maxEncH: 1080, camW: 640, camH: 480,
  }});
  s4.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'invite', title: '微信群通话邀请', name: 'Dev Group', caller: 'Alice', status: '🔔 邀请中…',
    mine: false, muted: false, camera: false, joinable: true, group: true, videoEnabled: true,
    videoMaxWidth: 640, videoMaxHeight: 480, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  s4.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const confGum = s4.gumCalls.find((c) => c && c.video);
  if (!confGum || confGum.video.width.ideal !== 640 || confGum.video.height.ideal !== 480) {{
    throw new Error('Expected SD 640x480 camera for conference call, got ' + JSON.stringify(confGum));
  }}

  console.log('HD_1080P_VIDEO_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("HD_1080P_VIDEO_OK", res.stdout)

    def test_call_html_hd_receive_probing_and_asymmetric_enc_dec_caps_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const MAIN_JS = {json.dumps(main_js)};

async function runScenario(opts) {{
  const timers = [];
  let nextTimerId = 1;
  const gumCalls = [];
  const encoderConfigs = [];
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      videoWidth: opts.camW || 1920, videoHeight: opts.camH || 1080, readyState: 4, srcObject: null,
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      play() {{ return Promise.resolve(); }},
      getBoundingClientRect() {{ return {{left: 200, top: 70, width: 100, height: 133}}; }},
      getContext() {{ return {{ save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}} }}; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor(url) {{ this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
  }}
  class FakeVideoEncoder {{
    static isConfigSupported(cfg) {{
      const ok = opts.supportedEncCodecs.includes(cfg.codec) && cfg.width <= opts.maxEncW && cfg.height <= opts.maxEncH;
      return Promise.resolve({{supported: ok}});
    }}
    constructor(init) {{ this._out = init.output; this.state = 'unconfigured'; this.encodeQueueSize = 0; }}
    configure(cfg) {{ encoderConfigs.push(cfg); this.state = 'configured'; }}
    encode(vf, o) {{
      const payload = new Uint8Array([0, 0, 0, 1, o && o.keyFrame ? 0x65 : 0x41]);
      this._out({{ type: o && o.keyFrame ? 'key' : 'delta', timestamp: vf.timestamp || 1000, byteLength: payload.byteLength, copyTo: (dst) => dst.set(payload) }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeVideoDecoder {{
    static isConfigSupported(cfg) {{
      const w = cfg.codedWidth || 640, h = cfg.codedHeight || 480;
      const ok = opts.supportedDecCodecs.includes(cfg.codec) && w <= opts.maxDecW && h <= opts.maxDecH;
      return Promise.resolve({{supported: ok}});
    }}
    constructor() {{ this.state = 'unconfigured'; }}
    configure() {{ this.state = 'configured'; }}
    decode() {{}}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeVideoFrame {{ constructor(src, o) {{ this.timestamp = (o && o.timestamp) || 0; }} close() {{}} }}
  class FakeAudioContext {{
    constructor() {{ this.state = 'running'; this.currentTime = 0; this.destination = {{}}; this.audioWorklet = {{ addModule: () => Promise.resolve() }}; }}
    resume() {{ return Promise.resolve(); }}
    close() {{ this.state = 'closed'; }}
    createMediaStreamSource() {{ return {{connect() {{}}}}; }}
    createMediaStreamDestination() {{ return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}}; }}
    createGain() {{ return {{gain: {{value: 1, setValueAtTime() {{}}, linearRampToValueAtTime() {{}}, setTargetAtTime() {{}}}}, connect() {{}}, disconnect() {{}}}}; }}
    createDynamicsCompressor() {{ return {{threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}}, connect() {{}}, disconnect() {{}}}}; }}
  }}
  class FakeWorkletNode {{ constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }} connect() {{}} }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tokhdrx123', search: '', hash: '' }},
    URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, ArrayBuffer, Math, JSON, Date, Number, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 100}},
    VideoEncoder: opts.noEncoder ? undefined : FakeVideoEncoder,
    VideoDecoder: opts.noDecoder ? undefined : FakeVideoDecoder,
    VideoFrame: FakeVideoFrame, AudioWorkletNode: FakeWorkletNode,
    setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
    clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
    setInterval: () => nextTimerId++, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 1280, innerHeight: 800, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: opts.ua || 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
    mediaDevices: {{
      getUserMedia: (c) => {{
        gumCalls.push(c);
        return Promise.resolve({{ getTracks: () => [{{kind: c.video ? 'video' : 'audio', stop() {{}}}}], getVideoTracks: () => [{{applyConstraints() {{ return Promise.resolve(); }}, stop() {{}}}}] }});
      }},
    }},
  }};

  vm.runInNewContext(MAIN_JS, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const auth = JSON.parse(ws.sent[0]);
  return {{ ws, els, timers, gumCalls, encoderConfigs, auth }};
}}

(async () => {{
  // 1) Decode-only 1080p H.264 browser (no VideoEncoder): advertises 1920x1080 for HD RX,
  //    but keeps camera capture at SD 640x480 for JPEG send.
  const s1 = await runScenario({{
    noEncoder: true,
    supportedDecCodecs: ['avc1.640028', 'avc1.64001f', 'avc1.42001e'],
    maxDecW: 1920, maxDecH: 1080, camW: 640, camH: 480,
  }});
  if (JSON.stringify(s1.auth.videoCaps.sendCodecs) !== '["jpeg"]'
      || JSON.stringify(s1.auth.videoCaps.receiveCodecs) !== '["h264","jpeg"]'
      || s1.auth.videoCaps.maxWidth !== 1920 || s1.auth.videoCaps.maxHeight !== 1080) {{
    throw new Error('Expected decode-only 1080p videoCaps, got ' + JSON.stringify(s1.auth.videoCaps));
  }}
  s1.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  s1.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const gum1 = s1.gumCalls.find((c) => c && c.video);
  if (!gum1 || gum1.video.width.ideal !== 640 || gum1.video.height.ideal !== 480) {{
    throw new Error('Decode-only JPEG sender should keep SD 640x480 camera, got ' + JSON.stringify(gum1));
  }}

  // 2) Asymmetric device: 720p H.264 encoder + 1080p H.264 decoder advertises 1920x1080 for HD RX,
  //    while clamping camera & outgoing H.264 encoder to 1280x720 @ 1500 kbps without a crash-step-down.
  const s2 = await runScenario({{
    supportedEncCodecs: ['avc1.42001f', 'avc1.42001e'], maxEncW: 1280, maxEncH: 720,
    supportedDecCodecs: ['avc1.420028', 'avc1.42001f', 'avc1.42001e'], maxDecW: 1920, maxDecH: 1080,
    camW: 1920, camH: 1080,
  }});
  if (s2.auth.videoCaps.maxWidth !== 1920 || s2.auth.videoCaps.maxHeight !== 1080) {{
    throw new Error('Expected 1920x1080 videoCaps when decoder supports 1080p, got ' + JSON.stringify(s2.auth.videoCaps));
  }}
  s2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  s2.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const gum2 = s2.gumCalls.find((c) => c && c.video);
  if (!gum2 || gum2.video.width.ideal !== 1280 || gum2.video.height.ideal !== 720) {{
    throw new Error('Expected 720p-capped camera for 720p encoder, got ' + JSON.stringify(gum2));
  }}
  s2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 15, bitrateKbps: 3375, active: true}},
    videoTracks: [{{id: 65538, codec: 'h264', maxWidth: 1920, maxHeight: 1080, name: 'Alice', active: true, watching: true}}],
    participants: [],
  }})}});
  const capT = s2.timers.find((x) => x.ms <= 100);
  if (!capT) throw new Error('Expected capture timer');
  capT.fn();
  if (!s2.encoderConfigs.length) throw new Error('Expected encoder configure');
  const cfg2 = s2.encoderConfigs[0];
  if (cfg2.codec !== 'avc1.42001f' || cfg2.width !== 720 || cfg2.height !== 1280 || cfg2.bitrate !== 1500000) {{
    throw new Error('Expected 720p Level 3.1 rotated encode @ 1500 kbps, got ' + JSON.stringify(cfg2));
  }}

  // 3) Decode-only 720p browser advertises 1280x720
  const s3 = await runScenario({{
    noEncoder: true,
    supportedDecCodecs: ['avc1.4d401f', 'avc1.42001e'], maxDecW: 1280, maxDecH: 720,
  }});
  if (s3.auth.videoCaps.maxWidth !== 1280 || s3.auth.videoCaps.maxHeight !== 720) {{
    throw new Error('Expected 1280x720 for 720p decode-only browser, got ' + JSON.stringify(s3.auth.videoCaps));
  }}

  console.log('HD_RX_PROBING_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("HD_RX_PROBING_OK", res.stdout)

    def test_call_html_hevc_opt_in_probing_hvcc_fallback_and_resize_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")

        def render_main_js(hevc_receive: bool) -> str:
            rendered = (
                html.replace("__NONCE__", "testnonce")
                .replace("__CFG__", json.dumps({"base": "/wxcall", "hevcReceive": hevc_receive}))
                .replace("__WORKLET__", json.dumps(worklet))
            )
            return re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        js_off = render_main_js(False)
        js_on = render_main_js(True)

        harness = f"""
const vm = require('vm');
const JS_OFF = {json.dumps(js_off)};
const JS_ON = {json.dumps(js_on)};

function wxv1Frame(trackId, kind, flags, ts, payloadBytes) {{
  const out = new Uint8Array(20 + payloadBytes.length);
  out.set([0x57, 0x58, 0x56, 0x31, kind, flags, 0, 0], 0);
  const dv = new DataView(out.buffer);
  dv.setUint32(8, trackId, false);
  dv.setUint32(16, ts, false);
  out.set(payloadBytes, 20);
  return out.buffer;
}}

async function runCase(opts) {{
  const sockets = [];
  const configureCalls = [];
  const drawnDims = [];
  const els = {{}};
  function makeEl(id) {{
    const el = {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      width: 0, height: 0,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      play() {{ return Promise.resolve(); }},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
      getContext() {{
        return {{
          save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}},
          drawImage() {{ drawnDims.push([el.width, el.height]); }},
        }};
      }},
    }};
    return el;
  }}
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  class FakeWS {{
    constructor(url) {{ this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}
  class StrictHevcVideoDecoder {{
    static isConfigSupported(cfg) {{
      const w = cfg.codedWidth || 640, h = cfg.codedHeight || 480;
      const isHevc = cfg.codec.startsWith('hvc1.') || cfg.codec.startsWith('hev1.');
      const isAvc = cfg.codec.startsWith('avc1.');
      if (isHevc) {{
        return Promise.resolve({{supported: !!opts.allowHevc && w <= (opts.maxHevcW || 1920) && h <= (opts.maxHevcH || 1080)}});
      }}
      if (isAvc) {{
        return Promise.resolve({{supported: !!opts.allowAvc && w <= (opts.maxAvcW || 640) && h <= (opts.maxAvcH || 480)}});
      }}
      return Promise.resolve({{supported: false}});
    }}
    constructor(init) {{ this._out = init.output; this._err = init.error; this.state = 'unconfigured'; this._cfg = null; }}
    configure(cfg) {{
      this._cfg = cfg;
      configureCalls.push({{codec: cfg.codec, hasDesc: !!cfg.description, descLen: cfg.description ? cfg.description.byteLength : 0, desc: cfg.description}});
      this.state = 'configured';
    }}
    decode(chunk) {{
      const cfg = this._cfg;
      const data = chunk.data;
      Promise.resolve().then(() => {{
        if (this.state === 'closed') return;
        if (opts.requireHvcc && !cfg.description) {{
          this.state = 'closed';
          this._err(new Error('EncodingError: HEVC Annex-B unsupported, need hvcC'));
          return;
        }}
        if (cfg.description) {{
          // Verify valid hvcC header version=1 and lengthSizeMinusOne=3, and 4-byte length-prefixed VCL chunk
          if (cfg.description[0] !== 1 || (cfg.description[21] & 0x03) !== 3) {{
            this.state = 'closed';
            this._err(new Error('Invalid hvcC record'));
            return;
          }}
          const dv = new DataView(data.buffer, data.byteOffset, data.byteLength);
          const nlen = dv.getUint32(0, false);
          if (nlen <= 0 || 4 + nlen > data.byteLength) {{
            this.state = 'closed';
            this._err(new Error('Invalid length-prefixed HEVC chunk'));
            return;
          }}
          // Ensure VPS(32)/SPS(33)/PPS(34) were stripped from HVCC slice payload
          const nalType = (data[4] >> 1) & 0x3f;
          if (nalType === 32 || nalType === 33 || nalType === 34) {{
            this.state = 'closed';
            this._err(new Error('Parameter set leaked into HVCC chunk: ' + nalType));
            return;
          }}
        }}
        const marker = data[data.byteLength - 1];
        const w = marker === 0xaa ? 1920 : 1280;
        const h = marker === 0xaa ? 1080 : 720;
        this._out({{displayWidth: w, displayHeight: h, codedWidth: w, codedHeight: h, close() {{}}}});
      }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeEncodedVideoChunk {{
    constructor(init) {{ this.type = init.type; this.timestamp = init.timestamp; this.data = init.data; }}
  }}

  const sandbox = {{
    window: null, document: null,
    navigator: {{ userAgent: opts.ua || 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0', mediaDevices: {{}} }},
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tokhevc123', search: '', hash: '' }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, VideoDecoder: StrictHevcVideoDecoder, EncodedVideoChunk: FakeEncodedVideoChunk,
    DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 0}},
    setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 1280, innerHeight: 800, addEventListener: () => {{}} }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};

  vm.runInNewContext(opts.hevcFlag ? JS_ON : JS_OFF, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const auth = JSON.parse(ws.sent[0]);
  return {{ ws, auth, configureCalls, drawnDims }};
}}

(async () => {{
  // 1) Default (hevcReceive=false): does NOT advertise h265 even when VideoDecoder supports HEVC
  const off = await runCase({{ hevcFlag: false, allowHevc: true, allowAvc: true, maxAvcW: 640, maxAvcH: 480 }});
  if (off.auth.videoCaps.receiveCodecs.includes('h265')) {{
    throw new Error('Expected h265 excluded when hevcReceive=false, got ' + JSON.stringify(off.auth.videoCaps));
  }}

  // 2) Opt-in (hevcReceive=true) on HEVC-capable browser: advertises h265 first + 1920x1080,
  //    parses SPS profile_tier_level (with 00 00 03 emulation prevention bytes!) -> L120,
  //    falls back cleanly from Annex-B to hvcC, and reconfigures on mid-call SPS change!
  const on = await runCase({{ hevcFlag: true, allowHevc: true, maxHevcW: 1920, maxHevcH: 1080, allowAvc: true, maxAvcW: 640, maxAvcH: 480, requireHvcc: true }});
  if (JSON.stringify(on.auth.videoCaps.receiveCodecs) !== '["h265","h264","jpeg"]'
      || on.auth.videoCaps.maxWidth !== 1920 || on.auth.videoCaps.maxHeight !== 1080) {{
    throw new Error('Expected h265+h264+jpeg 1920x1080 when hevcReceive=true, got ' + JSON.stringify(on.auth.videoCaps));
  }}

  on.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: false, watching: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoTracks: [{{id: 65538, codec: 'h265', maxWidth: 1920, maxHeight: 1080, name: 'Alice', active: true, watching: true}}],
  }})}});

  // Synthetic HEVC Annex-B keyframe:
  // VPS (nal_type=32 -> 0x40 0x01)
  // SPS (nal_type=33 -> 0x42 0x01): rbsp[0]=0x01 (max_sub_layers=0, nesting=1),
  //   ptl[0]=0x01 (Main), ptl[1..4]=0x60,0x00,0x00,0x00 (with EBSP 0x03 inserted after 0x00 0x00!),
  //   ptl[5..10]=0x90,0x00,0x00,0x00,0x00,0x00 (with EBSP 0x03!), ptl[11]=0x78 (120 = L120 = Level 4.0)
  // PPS (nal_type=34 -> 0x44 0x01)
  // IDR_W_RADL (nal_type=19 -> 0x26 0x01) with trailing marker 0xaa (1920x1080)
  const hevcKf1080 = [
    0, 0, 0, 1, 0x40, 0x01, 0x0c, 0x01, 0xff, 0xff,
    0, 0, 0, 1, 0x42, 0x01,
      0x01,
      0x01, 0x60, 0x00, 0x00, 0x03, 0x00,
      0x90, 0x00, 0x00, 0x03, 0x00, 0x00, 0x03, 0x00,
      0x78, 0xa0, 0x01,
    0, 0, 0, 1, 0x44, 0x01, 0xc1, 0x72,
    0, 0, 0, 1, 0x26, 0x01, 0xaf, 0xaa,
  ];
  // Second keyframe with Level 3.1 (0x5d = 93 = L93) and marker 0x55 (1280x720)
  const hevcKf720 = [
    0, 0, 0, 1, 0x40, 0x01, 0x0c, 0x01, 0xff, 0xff,
    0, 0, 0, 1, 0x42, 0x01,
      0x01,
      0x01, 0x60, 0x00, 0x00, 0x03, 0x00,
      0x90, 0x00, 0x00, 0x03, 0x00, 0x00, 0x03, 0x00,
      0x5d, 0xa0, 0x02,
    0, 0, 0, 1, 0x44, 0x01, 0xc1, 0x72,
    0, 0, 0, 1, 0x26, 0x01, 0xaf, 0x55,
  ];

  // Rotated 90 deg CW (flags = 0x05 -> 1080x1920 canvas)
  on.ws.onmessage({{data: wxv1Frame(65538, 2, 0x05, 10000, hevcKf1080)}});
  for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r));
  if (!on.drawnDims.length || on.drawnDims[0][0] !== 1080 || on.drawnDims[0][1] !== 1920) {{
    throw new Error('Expected rotated 1080x1920 HEVC draw after hvcC fallback, got ' + JSON.stringify(on.drawnDims) + ' cfgs=' + JSON.stringify(on.configureCalls.map((c) => [c.codec, c.hasDesc])));
  }}
  const hvccCfg = on.configureCalls.find((c) => c.hasDesc);
  if (!hvccCfg || !hvccCfg.codec.includes('.1.6.L120.90')) {{
    throw new Error('Expected parsed HEVC SPS codec *.1.6.L120.90 with hvcC description, got ' + JSON.stringify(on.configureCalls.map((c) => [c.codec, c.hasDesc])));
  }}

  // Mid-call SPS switch to Level 3.1 1280x720 unrotated (flags = 0x01)
  on.ws.onmessage({{data: wxv1Frame(65538, 2, 0x01, 30000, hevcKf720)}});
  for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r));
  const lastDim = on.drawnDims[on.drawnDims.length - 1];
  if (on.drawnDims.length < 2 || lastDim[0] !== 1280 || lastDim[1] !== 720) {{
    throw new Error('Expected mid-call HEVC resize to 1280x720, got ' + JSON.stringify(on.drawnDims));
  }}
  if (!on.configureCalls.some((c) => c.codec.includes('.1.6.L93.90'))) {{
    throw new Error('Expected mid-call HEVC codec reconfigure to L93, got ' + JSON.stringify(on.configureCalls.map((c) => [c.codec, c.hasDesc])));
  }}

  // 3) iOS/Safari ignores HEVC receive even when hevcReceive=true
  const ios = await runCase({{
    hevcFlag: true, allowHevc: true, allowAvc: true,
    ua: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1',
  }});
  if (JSON.stringify(ios.auth.videoCaps.receiveCodecs) !== '["jpeg"]') {{
    throw new Error('iOS/Safari must keep JPEG receive even when hevcReceive=true, got ' + JSON.stringify(ios.auth.videoCaps));
  }}

  console.log('HEVC_OPT_IN_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("HEVC_OPT_IN_OK", res.stdout)

    def test_call_html_direct_hd_24fps_camera_encoder_and_reconfig_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const MAIN_JS = {json.dumps(main_js)};

async function runFpsScenario(opts) {{
  const timers = [];
  let nextTimerId = 1;
  const gumCalls = [];
  const applyCalls = [];
  const encoderConfigs = [];
  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      videoWidth: opts.camW || 1920, videoHeight: opts.camH || 1080, readyState: 4, srcObject: null,
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      play() {{ return Promise.resolve(); }},
      getBoundingClientRect() {{ return {{left: 200, top: 70, width: 100, height: 133}}; }},
      getContext() {{ return {{ save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}} }}; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor(url) {{ this.url = url; this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; if (this.onclose) this.onclose(); }}
  }}
  class FakeVideoEncoder {{
    static isConfigSupported(cfg) {{
      const ok = !opts.noH264 && cfg.width <= 1920 && cfg.height <= 1080;
      return Promise.resolve({{supported: ok}});
    }}
    constructor(init) {{ this._out = init.output; this.state = 'unconfigured'; this.encodeQueueSize = 0; }}
    configure(cfg) {{ encoderConfigs.push(cfg); this.state = 'configured'; }}
    encode(vf, o) {{
      const payload = new Uint8Array([0, 0, 0, 1, o && o.keyFrame ? 0x65 : 0x41]);
      this._out({{ type: o && o.keyFrame ? 'key' : 'delta', timestamp: vf.timestamp || 1000, byteLength: payload.byteLength, copyTo: (dst) => dst.set(payload) }});
    }}
    close() {{ this.state = 'closed'; }}
  }}
  class FakeVideoFrame {{ constructor(src, o) {{ this.timestamp = (o && o.timestamp) || 0; }} close() {{}} }}
  class FakeAudioContext {{
    constructor() {{ this.state = 'running'; this.currentTime = 0; this.destination = {{}}; this.audioWorklet = {{ addModule: () => Promise.resolve() }}; }}
    resume() {{ return Promise.resolve(); }}
    close() {{ this.state = 'closed'; }}
    createMediaStreamSource() {{ return {{connect() {{}}}}; }}
    createMediaStreamDestination() {{ return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}}; }}
    createGain() {{ return {{gain: {{value: 1, setValueAtTime() {{}}, linearRampToValueAtTime() {{}}, setTargetAtTime() {{}}}}, connect() {{}}, disconnect() {{}}}}; }}
    createDynamicsCompressor() {{ return {{threshold: {{value: 0}}, knee: {{value: 0}}, ratio: {{value: 1}}, attack: {{value: 0}}, release: {{value: 0}}, connect() {{}}, disconnect() {{}}}}; }}
  }}
  class FakeWorkletNode {{ constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }} connect() {{}} }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{ protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com', pathname: '/wxcall/call/tok24fps', search: '', hash: '' }},
    URL: {{ createObjectURL: () => 'blob:worklet', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, ArrayBuffer, Math, JSON, Date, Number, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 100}},
    VideoEncoder: opts.noH264 ? undefined : FakeVideoEncoder, VideoFrame: FakeVideoFrame, AudioWorkletNode: FakeWorkletNode,
    setTimeout: (fn, ms) => {{ const id = nextTimerId++; timers.push({{id, fn, ms}}); return id; }},
    clearTimeout: (id) => {{ const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); }},
    setInterval: () => nextTimerId++, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 1280, innerHeight: 800, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
    mediaDevices: {{
      getUserMedia: (c) => {{
        gumCalls.push(c);
        return Promise.resolve({{
          getTracks: () => [{{kind: c.video ? 'video' : 'audio', stop() {{}}}}],
          getVideoTracks: () => [{{
            applyConstraints(next) {{ applyCalls.push(next); return Promise.resolve(); }},
            stop() {{}},
          }}],
        }});
      }},
    }},
  }};

  vm.runInNewContext(MAIN_JS, sandbox);
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const auth = JSON.parse(ws.sent[0]);
  return {{ ws, els, timers, gumCalls, applyCalls, encoderConfigs, auth }};
}}

(async () => {{
  // 1) H.264 browser advertises maxFps=24; JPEG-only browser advertises maxFps=15
  const h264 = await runFpsScenario({{ noH264: false }});
  if (h264.auth.videoCaps.maxFps !== 24) {{
    throw new Error('Expected H.264 browser videoCaps.maxFps=24, got ' + JSON.stringify(h264.auth.videoCaps));
  }}
  const jpeg = await runFpsScenario({{ noH264: true }});
  if (jpeg.auth.videoCaps.maxFps !== 15) {{
    throw new Error('Expected JPEG-only browser videoCaps.maxFps=15, got ' + JSON.stringify(jpeg.auth.videoCaps));
  }}

  // 2) Direct HD call with videoMaxFps=24 requests ideal frameRate=24, encodes at 24 fps, and schedules ~42ms ticks
  h264.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, videoMaxFps: 24, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  h264.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const vidGum = h264.gumCalls.find((c) => c && c.video);
  if (!vidGum || vidGum.video.frameRate.ideal !== 24) {{
    throw new Error('Expected frameRate.ideal=24 for direct HD call, got ' + JSON.stringify(vidGum));
  }}
  h264.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, videoMaxFps: 24, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 24, bitrateKbps: 3375, active: true}},
    videoTracks: [], participants: [],
  }})}});
  const t1 = h264.timers.find((x) => x.ms <= 100);
  h264.timers.splice(h264.timers.indexOf(t1), 1);
  t1.fn();
  if (!h264.encoderConfigs.length || h264.encoderConfigs[0].framerate !== 24) {{
    throw new Error('Expected encoder framerate=24, got ' + JSON.stringify(h264.encoderConfigs));
  }}
  const nextTick = h264.timers[h264.timers.length - 1];
  if (!nextTick || nextTick.ms !== 42) {{
    throw new Error('Expected 42ms tick for 24 fps, got ' + JSON.stringify(nextTick));
  }}

  // 3) Mid-call track update changing 15 -> 24 fps upgrades camera constraints and reconfigures encoder
  const up = await runFpsScenario({{ noH264: false }});
  up.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, videoMaxFps: 15, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  up.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  up.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, videoMaxFps: 15, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 15, bitrateKbps: 3375, active: true}},
    videoTracks: [], participants: [],
  }})}});
  const u1 = up.timers.find((x) => x.ms <= 100);
  up.timers.splice(up.timers.indexOf(u1), 1);
  u1.fn();
  if (up.encoderConfigs.length !== 1 || up.encoderConfigs[0].framerate !== 15) {{
    throw new Error('Expected initial 15 fps encode cfg, got ' + JSON.stringify(up.encoderConfigs));
  }}
  up.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信视频通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: true, elapsed: 2, videoCall: true, videoEnabled: true,
    videoMaxWidth: 1920, videoMaxHeight: 1080, videoMaxFps: 24, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 2, codec: 'h264', maxWidth: 1920, maxHeight: 1080, maxFps: 24, bitrateKbps: 3375, active: true}},
    videoTracks: [], participants: [],
  }})}});
  if (!up.applyCalls.length || up.applyCalls[up.applyCalls.length - 1].frameRate.ideal !== 24) {{
    throw new Error('Expected applyConstraints frameRate.ideal=24 on upgrade, got ' + JSON.stringify(up.applyCalls));
  }}
  const u2 = up.timers[up.timers.length - 1];
  u2.fn();
  if (up.encoderConfigs.length !== 2 || up.encoderConfigs[1].framerate !== 24) {{
    throw new Error('Expected encoder reconfigure to 24 fps, got ' + JSON.stringify(up.encoderConfigs));
  }}

  // 4) Conference call stays capped at 15 fps for both camera constraints and capture loop
  const conf = await runFpsScenario({{ noH264: false, camW: 640, camH: 480 }});
  conf.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'invite', title: '微信群通话邀请', name: 'Dev Group', caller: 'Alice', status: '🔔 邀请中…',
    mine: false, muted: false, camera: false, joinable: true, group: true, videoEnabled: true,
    videoMaxWidth: 640, videoMaxHeight: 480, videoMaxFps: 15, rate: 16000, frame: 320, videoTracks: [], participants: [],
  }})}});
  conf.els.actions.children[1].onclick();
  for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r));
  const confGum = conf.gumCalls.find((c) => c && c.video);
  if (!confGum || confGum.video.frameRate.ideal !== 15) {{
    throw new Error('Expected conference frameRate.ideal=15, got ' + JSON.stringify(confGum));
  }}
  conf.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信群视频通话', name: 'Dev Group', status: '🟢 通话中',
    mine: true, muted: false, camera: true, group: true, elapsed: 1, videoCall: true, videoEnabled: true,
    videoMaxWidth: 640, videoMaxHeight: 480, videoMaxFps: 15, rate: 16000, frame: 320,
    videoSend: {{id: 65537, generation: 1, codec: 'h264', maxWidth: 640, maxHeight: 480, maxFps: 24, bitrateKbps: 600, active: true}},
    videoTracks: [], participants: [],
  }})}});
  const c1 = conf.timers.find((x) => x.ms <= 100);
  conf.timers.splice(conf.timers.indexOf(c1), 1);
  c1.fn();
  if (!conf.encoderConfigs.length || conf.encoderConfigs[0].framerate !== 15) {{
    throw new Error('Expected conference encoder framerate capped at 15, got ' + JSON.stringify(conf.encoderConfigs));
  }}

  console.log('HD_24FPS_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("HD_24FPS_OK", res.stdout)

    def test_android_voice_call_selects_earpiece_comm_input_and_toggles_speaker_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const MAIN_JS = {json.dumps(main_js)};

async function flush(n = 10) {{
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
}}

async function runAndroidCase(opts) {{
  let micPermitted = !!opts.preGranted;
  let usbConnected = false;
  let activeCommRoute = 'normal';
  let commModeDropsWhileLive = 0;
  let liveInputTracks = 0;
  let pcCreated = 0;
  const gumCalls = [];
  const ctxSinks = [];
  const mediaListeners = {{}};
  const gains = [];

  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      videoWidth: 640, videoHeight: 480, readyState: 4, srcObject: null,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      setAttribute() {{}},
      play() {{ return Promise.resolve(); }},
      pause() {{}},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
      getContext() {{ return {{save() {{}}, restore() {{}}, setTransform() {{}}, translate() {{}}, rotate() {{}}, drawImage() {{}}}}; }},
    }};
  }}
  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}
  class FakeRTCPeerConnection {{
    constructor() {{ pcCreated++; }}
    close() {{}}
  }}
  class FakeAudioContext {{
    constructor() {{
      this.state = 'running'; this.currentTime = 0; this.destination = {{isDest: true}};
      this.audioWorklet = {{ addModule: () => Promise.resolve() }};
    }}
    resume() {{ return Promise.resolve(); }}
    close() {{ this.state = 'closed'; }}
    setSinkId(id) {{
      if (!opts.exposeOutputSinks) return Promise.reject(new Error('NotFoundError'));
      ctxSinks.push(id);
      return Promise.resolve();
    }}
    createMediaStreamSource(s) {{ return {{stream: s, connect() {{}}, disconnect() {{}}}}; }}
    createMediaStreamDestination() {{ return {{stream: {{getAudioTracks: () => [{{kind: 'audio'}}]}}}}; }}
    createGain() {{
      const g = {{gain: {{value: 1, setTargetAtTime(v) {{ this.value = v; }}}}, connect() {{}}, disconnect() {{}}}};
      gains.push(g);
      return g;
    }}
    createDynamicsCompressor() {{
      return {{threshold: {{}}, knee: {{}}, ratio: {{}}, attack: {{}}, release: {{}}, connect() {{}}, disconnect() {{}}}};
    }}
  }}
  class FakeWorkletNode {{
    constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }}
    connect() {{}}
    disconnect() {{}}
  }}

  function selectDefaultAndroidCommRoute() {{
    return usbConnected ? 'usb-headset' : 'speakerphone';
  }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    location: {{
      protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
      pathname: '/wxcall/call/tokand123', search: '',
      hash: opts.isTg ? '#tgWebAppData=query_id%3D1%26user%3D%257B%2522id%2522%253A999%257D' : '',
    }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 0}}, AudioWorkletNode: FakeWorkletNode, RTCPeerConnection: FakeRTCPeerConnection,
    setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{ isSecureContext: true, innerWidth: 390, innerHeight: 844, AudioContext: FakeAudioContext }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'), getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => makeEl(tag), createTextNode: (t) => ({{textContent: t}}),
    addEventListener: () => {{}}, hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36'
      + (opts.isTg ? ' Telegram-Android/11.4' : ''),
    permissions: {{
      query: () => Promise.resolve({{state: micPermitted ? 'granted' : 'prompt', onchange: null}}),
    }},
    mediaDevices: {{
      addEventListener: (ev, fn) => {{ (mediaListeners[ev] = mediaListeners[ev] || []).push(fn); }},
      enumerateDevices: () => {{
        if (!micPermitted) {{
          return Promise.resolve([
            {{kind: 'audioinput', deviceId: '', label: ''}},
            {{kind: 'audiooutput', deviceId: '', label: ''}},
          ]);
        }}
        // Mirrors Chromium Android AudioManagerAndroid:
        // GetAudioOutputDeviceNames returns only 'default' (unless per-stream output sinks enabled);
        // GetAudioInputDeviceNames returns synthetic communication devices ('Speakerphone', 'Headset earpiece', 'USB audio').
        const list = [
          {{kind: 'audioinput', deviceId: 'default', label: 'Default'}},
          {{kind: 'audioinput', deviceId: 'comm-spk', label: 'Speakerphone'}},
          {{kind: 'audioinput', deviceId: 'comm-ear', label: 'Headset earpiece'}},
          {{kind: 'audiooutput', deviceId: 'default', label: 'Default'}},
        ];
        if (usbConnected) list.push({{kind: 'audioinput', deviceId: 'comm-usb', label: 'USB audio'}});
        if (opts.exposeOutputSinks) {{
          list.push(
            {{kind: 'audiooutput', deviceId: 'out-ear', label: 'Headset earpiece'}},
            {{kind: 'audiooutput', deviceId: 'out-spk', label: 'Speakerphone'}},
          );
        }}
        return Promise.resolve(list);
      }},
      getUserMedia: (c) => {{
        if (c && c.video && !c.audio) {{
          return Promise.resolve({{
            getTracks: () => [{{kind: 'video', stop() {{}}}}],
            getVideoTracks: () => [{{kind: 'video', applyConstraints: () => Promise.resolve(), stop() {{}}}}],
          }});
        }}
        gumCalls.push(c);
        if (opts.singleClientHal && liveInputTracks > 0) {{
          const err = new Error('AudioRecord busy');
          err.name = 'NotReadableError';
          return Promise.reject(err);
        }}
        micPermitted = true;
        const dev = c && typeof c.audio === 'object' && c.audio.deviceId;
        const reqId = (dev && (dev.exact || dev.ideal)) || (typeof dev === 'string' ? dev : '');
        if (reqId === 'comm-ear') activeCommRoute = 'earpiece';
        else if (reqId === 'comm-spk') activeCommRoute = 'speakerphone';
        else if (reqId === 'comm-usb') activeCommRoute = 'usb-headset';
        else if (!reqId || reqId === 'default') activeCommRoute = selectDefaultAndroidCommRoute();
        else {{
          const err = new Error('Unknown device');
          err.name = 'OverconstrainedError';
          return Promise.reject(err);
        }}
        liveInputTracks++;
        let stopped = false;
        const track = {{
          kind: 'audio', readyState: 'live', muted: false, enabled: true,
          getSettings: () => ({{deviceId: reqId || 'default'}}),
          addEventListener() {{}},
          stop() {{
            if (stopped) return;
            stopped = true;
            liveInputTracks--;
            if (liveInputTracks === 0) commModeDropsWhileLive++;
          }},
        }};
        return Promise.resolve({{
          getAudioTracks: () => [track],
          getTracks: () => [track],
        }});
      }},
    }},
  }};

  vm.runInNewContext(MAIN_JS, sandbox);
  await flush();
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  await flush();

  return {{
    ws, els, gumCalls, ctxSinks, gains,
    getRoute: () => activeCommRoute,
    getPcCreated: () => pcCreated,
    getCommDrops: () => commModeDropsWhileLive,
    getLiveTracks: () => liveInputTracks,
    setUsb: (on) => {{
      usbConnected = on;
      for (const fn of (mediaListeners.devicechange || [])) fn();
    }},
  }};
}}

(async () => {{
  // 1) Telegram Android Mini App (first-time mic grant, standard dual-open HAL):
  //    Answering voice call must route to 'earpiece' (NOT Chromium's default 'speakerphone'), bypass WebRTC loopback, and use 0.45 gain.
  const tgFirst = await runAndroidCase({{ isTg: true, preGranted: false }});
  tgFirst.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: 'Alice', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});
  tgFirst.els.actions.children[1].onclick();
  await flush(14);
  tgFirst.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: 'Alice', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});
  await flush(10);

  if (tgFirst.getRoute() !== 'earpiece') {{
    throw new Error('Expected first-time Telegram Android voice answer to route to earpiece, got ' + tgFirst.getRoute());
  }}
  if (tgFirst.getPcCreated() !== 0) {{
    throw new Error('Expected Telegram Android WebView pcCreated=0, got ' + tgFirst.getPcCreated());
  }}
  if (tgFirst.gains[0].gain.value !== 0.45) {{
    throw new Error('Expected earpiece voiceGain=0.45, got ' + tgFirst.gains[0].gain.value);
  }}
  if (tgFirst.getLiveTracks() !== 1 || tgFirst.getCommDrops() !== 0) {{
    throw new Error('Expected seamless stream handoff with 1 live track & 0 comm-mode drops, got tracks=' + tgFirst.getLiveTracks() + ', drops=' + tgFirst.getCommDrops());
  }}

  // Toggle speaker ON -> routes to 'speakerphone' & gain=1.8 without dropping MODE_IN_COMMUNICATION
  tgFirst.els.actions.children[1].onclick();
  await flush(10);
  if (tgFirst.getRoute() !== 'speakerphone' || tgFirst.gains[0].gain.value !== 1.8 || tgFirst.getCommDrops() !== 0) {{
    throw new Error('Expected speaker ON -> speakerphone & gain=1.8, got route=' + tgFirst.getRoute() + ', gain=' + tgFirst.gains[0].gain.value);
  }}

  // Toggle speaker OFF -> routes back to 'earpiece' & gain=0.45
  tgFirst.els.actions.children[1].onclick();
  await flush(10);
  if (tgFirst.getRoute() !== 'earpiece' || tgFirst.gains[0].gain.value !== 0.45 || tgFirst.getLiveTracks() !== 1) {{
    throw new Error('Expected speaker OFF -> earpiece & gain=0.45, got route=' + tgFirst.getRoute() + ', gain=' + tgFirst.gains[0].gain.value);
  }}

  // Plug in USB-C earphones ('USB audio') -> switches to 'usb-headset'; speaker ON overrides to 'speakerphone'; unplugging with speaker OFF returns to 'earpiece'
  tgFirst.setUsb(true);
  await flush(10);
  if (tgFirst.getRoute() !== 'usb-headset') {{
    throw new Error('Expected USB audio plug-in to route to usb-headset, got ' + tgFirst.getRoute());
  }}
  tgFirst.els.actions.children[1].onclick(); // speaker ON
  await flush(10);
  if (tgFirst.getRoute() !== 'speakerphone') {{
    throw new Error('Expected speaker ON to override USB headset to speakerphone, got ' + tgFirst.getRoute());
  }}
  tgFirst.els.actions.children[1].onclick(); // speaker OFF (still USB plugged)
  await flush(10);
  if (tgFirst.getRoute() !== 'usb-headset') {{
    throw new Error('Expected speaker OFF with USB plugged to return to usb-headset, got ' + tgFirst.getRoute());
  }}
  tgFirst.setUsb(false); // unplug USB
  await flush(10);
  if (tgFirst.getRoute() !== 'earpiece') {{
    throw new Error('Expected USB unplug with speaker OFF to return to earpiece (not speakerphone), got ' + tgFirst.getRoute());
  }}

  // 2) Pre-granted mic permission + single-client AudioRecord HAL + discrete output sinks on tgAndroidWebView:
  //    Initial getUserMedia directly requests 'comm-ear' in 1 call, and speaker ON->OFF also resets ctx.setSinkId back to 'out-ear'!
  const tgPre = await runAndroidCase({{ isTg: true, preGranted: true, singleClientHal: true, exposeOutputSinks: true }});
  tgPre.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: 'Bob', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});
  tgPre.els.actions.children[1].onclick();
  await flush(12);
  tgPre.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: 'Bob', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});
  await flush(10);
  if (tgPre.gumCalls.length !== 1 || tgPre.getRoute() !== 'earpiece') {{
    throw new Error('Expected pre-granted Android answer to request earpiece in 1 getUserMedia call, got calls=' + tgPre.gumCalls.length + ', route=' + tgPre.getRoute());
  }}
  if (tgPre.ctxSinks[tgPre.ctxSinks.length - 1] !== 'out-ear') {{
    throw new Error('Expected tgAndroidWebView to also apply out-ear sinkId when available, got ' + JSON.stringify(tgPre.ctxSinks));
  }}
  tgPre.els.actions.children[1].onclick(); // speaker ON on single-client HAL
  await flush(12);
  if (tgPre.getRoute() !== 'speakerphone' || tgPre.ctxSinks[tgPre.ctxSinks.length - 1] !== 'out-spk') {{
    throw new Error('Expected single-client HAL speaker ON -> speakerphone & out-spk, got route=' + tgPre.getRoute() + ', sinks=' + JSON.stringify(tgPre.ctxSinks));
  }}
  tgPre.els.actions.children[1].onclick(); // speaker OFF on tgAndroidWebView
  await flush(12);
  if (tgPre.getRoute() !== 'earpiece' || tgPre.ctxSinks[tgPre.ctxSinks.length - 1] !== 'out-ear') {{
    throw new Error('Expected tgAndroidWebView speaker OFF -> earpiece & out-ear, got route=' + tgPre.getRoute() + ', sinks=' + JSON.stringify(tgPre.ctxSinks));
  }}

  // 3) Android Video call without headset defaults to 'speakerphone', NOT 'earpiece'!
  const tgVid = await runAndroidCase({{ isTg: true, preGranted: true }});
  tgVid.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信视频来电', name: 'Carol', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: true, videoEnabled: true, rate: 16000, frame: 320,
  }})}});
  tgVid.els.actions.children[1].onclick();
  await flush(12);
  if (tgVid.getRoute() !== 'speakerphone') {{
    throw new Error('Expected Android video call answer to use speakerphone, got ' + tgVid.getRoute());
  }}

  console.log('ANDROID_EARPIECE_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("ANDROID_EARPIECE_OK", res.stdout)

    def test_ios_voice_call_earpiece_mediastream_sink_and_gesture_routing_in_node(self):
        import re
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        web_dir = Path(__file__).resolve().parent.parent / "bridge" / "web"
        html = (web_dir / "call.html").read_text(encoding="utf-8")
        worklet = (web_dir / "worklet.js").read_text(encoding="utf-8")
        rendered = (
            html.replace("__NONCE__", "testnonce")
            .replace("__CFG__", json.dumps({"base": "/wxcall"}))
            .replace("__WORKLET__", json.dumps(worklet))
        )
        main_js = re.findall(r'<script nonce="testnonce">([\s\S]*?)</script>', rendered)[1]

        harness = f"""
const vm = require('vm');
const MAIN_JS = {json.dumps(main_js)};

async function flush(n = 10) {{
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
}}

async function runIosCase(opts) {{
  let inUserGesture = false;
  let speakersExposed = !opts.hideOutputsBeforeGum;
  // Mirrors WebKit AudioSessionIOS.mm: PlayAndRecord defaults to DefaultToSpeaker ('speaker')
  // unless an HTMLMediaElement playing a MediaStream sets sinkId to Receiver ('ios-receiver').
  let iosHardwareRoute = 'speaker';
  const docListeners = {{}};
  const sinkCalls = [];
  const audioEls = [];
  const gains = [];
  let destDisconnects = 0;

  function makeEl(id) {{
    return {{
      id: id || '', className: '', textContent: '', _html: '', hidden: false, disabled: false,
      paused: true, srcObject: null, parentNode: null,
      get innerHTML() {{ return this._html; }},
      set innerHTML(v) {{ this._html = v; if (!v) this.children = []; }},
      style: {{}}, children: [], listeners: {{}},
      classList: {{
        _set: new Set(),
        add(c) {{ this._set.add(c); }},
        remove(c) {{ this._set.delete(c); }},
        toggle(c, on) {{ if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }},
        contains(c) {{ return this._set.has(c); }},
      }},
      appendChild(ch) {{ ch.parentNode = this; this.children.push(ch); return ch; }},
      removeChild(ch) {{ ch.parentNode = null; this.children = this.children.filter((x) => x !== ch); }},
      addEventListener(ev, fn) {{ (this.listeners[ev] = this.listeners[ev] || []).push(fn); }},
      setAttribute() {{}},
      removeAttribute() {{}},
      load() {{ if (inUserGesture) this._gestureUnlocked = true; }},
      play() {{
        if (inUserGesture) this._gestureUnlocked = true;
        this.paused = false;
        if (this.srcObject && this._sinkId === 'ios-receiver') iosHardwareRoute = 'earpiece';
        return Promise.resolve();
      }},
      pause() {{ this.paused = true; }},
      getBoundingClientRect() {{ return {{left: 0, top: 0, width: 100, height: 100}}; }},
      getContext() {{ return {{}}; }},
    }};
  }}

  function makeAudioEl() {{
    const el = makeEl('audio');
    el._sinkId = '';
    el.setSinkId = (id) => {{
      const norm = id || '';
      sinkCalls.push({{id: norm, inGesture: inUserGesture}});
      // Mirrors WebKit HTMLMediaElement.cpp:4125: SpeakerSelectionRequiresUserGesture is checked FIRST,
      // even before checking whether deviceId == m_audioOutputHashedDeviceId!
      if (!inUserGesture) {{
        const err = new Error('A user gesture is required');
        err.name = 'NotAllowedError';
        return Promise.reject(err);
      }}
      el._sinkId = norm;
      if (norm === 'ios-receiver') {{
        if (el.srcObject && !el.paused) iosHardwareRoute = 'earpiece';
      }} else {{
        iosHardwareRoute = 'speaker';
      }}
      return Promise.resolve();
    }};
    audioEls.push(el);
    return el;
  }}

  const els = {{}};
  ['stage', 'pip', 'selfVideo', 'main', 'avatar', 'title', 'name', 'status', 'timer', 'peers', 'hint', 'actions'].forEach((id) => {{
    els[id] = makeEl(id);
  }});
  els.stage.hidden = true; els.pip.hidden = true; els.peers.hidden = true;

  const sockets = [];
  class FakeWS {{
    constructor() {{ this.readyState = 0; this.bufferedAmount = 0; this.sent = []; sockets.push(this); }}
    send(d) {{ this.sent.push(d); }}
    close() {{ this.readyState = 3; }}
  }}

  // iOS WebKit AudioContext does NOT implement AudioContext.prototype.setSinkId (AudioContextSetSinkIdEnabled=false)
  class FakeIosAudioContext {{
    constructor() {{
      this.sampleRate = 48000;
      this.state = 'running';
      this.currentTime = 0;
      this.destination = {{isDest: true}};
      this.audioWorklet = {{ addModule: () => Promise.resolve() }};
    }}
    createBuffer(ch, len, sr) {{ return {{ch, len, sr}}; }}
    createBufferSource() {{ return {{buffer: null, connect() {{}}, start() {{}}}}; }}
    resume() {{ this.state = 'running'; return Promise.resolve(); }}
    close() {{ this.state = 'closed'; return Promise.resolve(); }}
    createMediaStreamSource(s) {{ return {{stream: s, connect() {{}}, disconnect() {{}}}}; }}
    createMediaStreamDestination() {{
      return {{isMsd: true, stream: {{id: 'msd-stream', getAudioTracks: () => [{{kind: 'audio'}}]}}}};
    }}
    createGain() {{
      const g = {{
        gain: {{value: 1, setValueAtTime(v) {{ this.value = v; }}, linearRampToValueAtTime(v) {{ this.value = v; }}, setTargetAtTime(v) {{ this.value = v; }}}},
        connect(t) {{ return t; }},
        disconnect(t) {{ if (t && t.isDest) destDisconnects++; }},
      }};
      gains.push(g);
      return g;
    }}
    createDynamicsCompressor() {{
      return {{
        threshold: {{}}, knee: {{}}, ratio: {{}}, attack: {{}}, release: {{}},
        connect(t) {{ return t; }},
        disconnect(t) {{ if (t && t.isDest) destDisconnects++; }},
      }};
    }}
  }}
  class FakeWorkletNode {{
    constructor() {{ this.port = {{ onmessage: null, postMessage() {{}} }}; }}
    connect() {{}}
    disconnect() {{}}
  }}

  const sandbox = {{
    window: null, document: null, navigator: null,
    HTMLMediaElement: {{ prototype: {{ setSinkId() {{}} }} }},
    location: {{
      protocol: 'https:', host: 'call.example.com', origin: 'https://call.example.com',
      pathname: '/wxcall/call/tokios123', search: '',
      hash: '#tgWebAppData=query_id%3D1%26user%3D%257B%2522id%2522%253A999%257D',
    }},
    sessionStorage: {{ getItem: () => '', setItem: () => {{}} }},
    URL: {{ createObjectURL: () => 'blob:w', revokeObjectURL: () => {{}} }},
    Blob: class {{}}, WebSocket: FakeWS, DataView, Uint8Array, Int16Array, Float32Array, ArrayBuffer, Math, Number, JSON, Date, String,
    Promise, Set, Map, Array, Object, Error, URLSearchParams, encodeURIComponent, decodeURIComponent,
    performance: {{now: () => 100}}, AudioWorkletNode: FakeWorkletNode,
    setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  }};
  sandbox.window = Object.assign(sandbox, {{
    isSecureContext: true, innerWidth: 390, innerHeight: 844, webkitAudioContext: FakeIosAudioContext,
  }});
  sandbox.window.parent = sandbox.window;
  sandbox.document = {{
    body: makeEl('body'),
    getElementById: (id) => els[id] || makeEl(id),
    createElement: (tag) => (tag === 'audio' ? makeAudioEl() : makeEl(tag)),
    createTextNode: (t) => ({{textContent: t}}),
    addEventListener: (ev, fn) => {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
    hidden: false,
  }};
  sandbox.navigator = {{
    userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
    audioSession: {{
      _type: 'auto',
      get type() {{ return this._type; }},
      set type(v) {{
        this._type = v;
        if (v === 'play-and-record' && !audioEls.some((e) => e.srcObject && !e.paused && e._sinkId === 'ios-receiver')) {{
          iosHardwareRoute = 'speaker';
        }}
      }},
    }},
    permissions: {{ query: () => Promise.resolve({{state: speakersExposed ? 'granted' : 'prompt', onchange: null}}) }},
    mediaDevices: {{
      enumerateDevices: () => {{
        if (!speakersExposed) return Promise.resolve([]);
        // Note: iOS often labels built-in speaker with device model 'iPhone' rather than 'Speaker'!
        return Promise.resolve([
          {{kind: 'audioinput', deviceId: 'ios-mic', label: 'iPhone 麦克风'}},
          {{kind: 'audiooutput', deviceId: 'ios-iphone', label: 'iPhone'}},
          {{kind: 'audiooutput', deviceId: 'ios-receiver', label: '听筒'}},
        ]);
      }},
      getUserMedia: () => new Promise((resolve) => {{
        setImmediate(() => {{
          speakersExposed = true;
          resolve({{
            getTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
            getAudioTracks: () => [{{kind: 'audio', readyState: 'live', muted: false, enabled: true, stop() {{}}}}],
          }});
        }});
      }}),
    }},
  }};

  vm.runInNewContext(MAIN_JS, sandbox);
  await flush();
  const ws = sockets[0]; ws.readyState = 1; await ws.onopen();
  await flush();

  function tapButton(btn) {{
    inUserGesture = true;
    try {{
      for (const fn of (docListeners.touchend || [])) fn();
      for (const fn of (btn.listeners.touchend || [])) fn();
      for (const fn of (docListeners.click || [])) fn();
      btn.onclick();
    }} finally {{
      inUserGesture = false;
    }}
  }}

  function tapScreen() {{
    inUserGesture = true;
    try {{
      for (const fn of (docListeners.touchend || [])) fn();
    }} finally {{
      inUserGesture = false;
    }}
  }}

  return {{
    ws, els, gains, sinkCalls, audioEls,
    tapButton, tapScreen,
    getRoute: () => iosHardwareRoute,
    getDestDisconnects: () => destDisconnects,
  }};
}}

(async () => {{
  // 1) Normal iOS voice call (ExposeSpeakersWithoutMicrophoneEnabled=true or mic already permitted):
  //    Tapping "接听" synchronously primes <audio>.setSinkId('ios-receiver') inside the user gesture,
  //    wires MediaStreamDestination -> <audio>, disconnects direct ctx.destination, and routes to 'earpiece'!
  const ios1 = await runIosCase({{ hideOutputsBeforeGum: false }});
  ios1.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: '宝子', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});
  ios1.tapButton(ios1.els.actions.children[1]);
  await flush(14);
  ios1.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: '宝子', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});
  await flush(10);

  if (ios1.getRoute() !== 'earpiece') {{
    throw new Error('Expected iOS voice call answer to route to earpiece via MediaStream <audio>.setSinkId, got ' + ios1.getRoute() + ', sinkCalls=' + JSON.stringify(ios1.sinkCalls));
  }}
  if (ios1.getDestDisconnects() < 1) {{
    throw new Error('Expected direct ctx.destination disconnected once MediaStream <audio> started playing');
  }}
  if (ios1.gains[0].gain.value !== 0.45) {{
    throw new Error('Expected iOS earpiece gain=0.45, got ' + ios1.gains[0].gain.value);
  }}

  // Tapping "扬声器" (even when built-in speaker is labeled 'iPhone' rather than 'Speaker') resets setSinkId('') synchronously inside the tap gesture!
  ios1.tapButton(ios1.els.actions.children[1]);
  await flush(10);
  if (ios1.getRoute() !== 'speaker' || ios1.gains[0].gain.value !== 1.8) {{
    throw new Error('Expected iOS speaker ON to reset sinkId and route to speaker with gain=1.8, got route=' + ios1.getRoute() + ', gain=' + ios1.gains[0].gain.value + ', sinkCalls=' + JSON.stringify(ios1.sinkCalls));
  }}

  // Tapping "扬声器" OFF switches right back to 'earpiece' inside the tap gesture!
  ios1.tapButton(ios1.els.actions.children[1]);
  await flush(10);
  if (ios1.getRoute() !== 'earpiece' || ios1.gains[0].gain.value !== 0.45) {{
    throw new Error('Expected iOS speaker OFF to restore earpiece & gain=0.45, got route=' + ios1.getRoute());
  }}

  // 2) First-time mic prompt hid audiooutput until after getUserMedia resolved (outside gesture):
  //    Post-await setSinkId rejection queues pendingSinkId, and the next user touch synchronously switches to 'earpiece'!
  const ios2 = await runIosCase({{ hideOutputsBeforeGum: true }});
  ios2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'ringing', title: '微信语音来电', name: '小明', status: '🔔 响铃中…',
    mine: false, muted: false, camera: false, answerable: true, videoCall: false, rate: 16000, frame: 320,
  }})}});
  ios2.tapButton(ios2.els.actions.children[1]);
  await flush(14);
  ios2.ws.onmessage({{data: JSON.stringify({{
    type: 'state', phase: 'active', title: '微信语音通话', name: '小明', status: '🟢 通话中',
    mine: true, muted: false, camera: false, elapsed: 1, videoCall: false, rate: 16000, frame: 320,
  }})}});
  await flush(10);
  // Before user touches again, gesture-gated setSinkId was deferred; one screen touch promotes pendingSinkId -> 'earpiece'!
  ios2.tapScreen();
  await flush(8);
  if (ios2.getRoute() !== 'earpiece') {{
    throw new Error('Expected deferred pendingSinkId on iOS to switch to earpiece on next user touch, got ' + ios2.getRoute() + ', sinkCalls=' + JSON.stringify(ios2.sinkCalls));
  }}

  console.log('IOS_EARPIECE_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("IOS_EARPIECE_OK", res.stdout)


