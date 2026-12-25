"""Tests for agent-wechat 3.0.0 compatibility:
- Calls Protocol v3 (WXCM binary media framing, sendTracks[], track.start, v2 rejection)
- Media-close vs call.state(ended) race guard
- Enterprise WeChat (@im.chatroom) group recognition and TP media error reasons
- Oversized forwarded chat history (49:40) rendering and message.updated in-place refresh
"""
from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import WSMsgType, web
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.wechat import WeChatClient, WeChatError
from tests.fakes import FakeBot, FakeDaemon, FakeUser, _FakeCallsSocket, _button_urls
from tests.test_groups import GroupDaemon


class _FakeV3MediaSocket:
    """Test double for a v3 CallsSocket recording both JSON and binary WXCM frames."""

    def __init__(self):
        self.sent_json: list[dict] = []
        self.sent_bytes: list[bytes] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def send_json(self, obj: dict) -> None:
        self.sent_json.append(obj)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def events(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(None)


class WxcmCodecTests(unittest.TestCase):
    def test_wxcm_encode_decode_matches_upstream_wire_vector(self):
        from bridge.wechat import (
            WXCM_KIND_JPEG,
            WXCM_KIND_PCM_S16LE,
            decode_wxcm_frame,
            encode_wxcm_frame,
        )

        pcm = struct.pack("<3h", -32768, 32767, -1) + b"\x00" * 154  # 160 bytes total
        encoded = encode_wxcm_frame(
            0x01020304,
            2,
            pcm,
            kind=WXCM_KIND_PCM_S16LE,
            sequence=3,
            timestamp_micros=10_000,
        )
        # Hand-derived literal header from upstream wechat-call-contracts/src/pcm_envelope.rs
        expected_header = bytes([
            0x57, 0x58, 0x43, 0x4D,  # "WXCM"
            3,                       # version = 3
            1,                       # kind = PcmS16le
            0, 0,                    # flags = 0
            1, 2, 3, 4,              # track_id = 0x01020304
            0, 0, 0, 2,              # generation = 2
            0, 0, 0, 0, 0, 0, 0, 3,  # sequence = 3
            0, 0, 0, 0, 0, 0, 0x27, 0x10,  # timestamp_micros = 10_000
            0, 0, 0, 0xA0,           # payload_length = 160
        ])
        self.assertEqual(encoded[:36], expected_header)
        self.assertEqual(encoded[36:42], bytes([0x00, 0x80, 0xFF, 0x7F, 0xFF, 0xFF]))

        decoded = decode_wxcm_frame(encoded)
        self.assertIsNotNone(decoded)
        assert decoded is not None
        self.assertEqual(decoded["kind"], WXCM_KIND_PCM_S16LE)
        self.assertEqual(decoded["flags"], 0)
        self.assertEqual(decoded["trackId"], 0x01020304)
        self.assertEqual(decoded["generation"], 2)
        self.assertEqual(decoded["sequence"], 3)
        self.assertEqual(decoded["timestampMicros"], 10_000)
        self.assertEqual(decoded["payload"], pcm)

        # Video frame (JPEG) with keyframe + 90 deg rotation flags decodes cleanly
        vid = encode_wxcm_frame(65538, 1, b"\xff\xd8\xff\xd9", kind=WXCM_KIND_JPEG, flags=0x0005, sequence=1)
        vdec = decode_wxcm_frame(vid)
        self.assertIsNotNone(vdec)
        assert vdec is not None
        self.assertEqual((vdec["kind"], vdec["flags"], vdec["payload"]), (WXCM_KIND_JPEG, 0x0005, b"\xff\xd8\xff\xd9"))

        # Malformed frames must be rejected
        self.assertIsNone(decode_wxcm_frame(encoded[:-1]))           # truncated
        self.assertIsNone(decode_wxcm_frame(encoded + b"\x00"))      # trailing byte
        self.assertIsNone(decode_wxcm_frame(b"NOPE" + encoded[4:]))  # bad magic
        bad_ver = bytearray(encoded)
        bad_ver[4] = 2
        self.assertIsNone(decode_wxcm_frame(bytes(bad_ver)))         # wrong version
        bad_pcm_flags = bytearray(encoded)
        bad_pcm_flags[7] = 1
        self.assertIsNone(decode_wxcm_frame(bytes(bad_pcm_flags)))   # non-zero PCM flags
        zero_track = bytearray(encoded)
        zero_track[8:12] = b"\x00\x00\x00\x00"
        self.assertIsNone(decode_wxcm_frame(bytes(zero_track)))      # track_id == 0
        zero_gen = bytearray(encoded)
        zero_gen[12:16] = b"\x00\x00\x00\x00"
        self.assertIsNone(decode_wxcm_frame(bytes(zero_gen)))        # generation == 0


class CallsProtocolV3SocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_and_media_socket_v3_negotiation_and_binary_wxcm_roundtrip(self):
        from bridge.wechat import (
            WXCM_KIND_JPEG,
            WXCM_KIND_PCM_S16LE,
            decode_wxcm_frame,
            encode_wxcm_frame,
        )

        control_seen: list[dict] = []
        media_seen_json: list[dict] = []
        media_seen_bin: list[bytes] = []

        async def control(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json()
            control_seen.append(hello)
            if 3 not in (hello.get("supportedProtocolVersions") or []):
                await ws.send_json({"type": "protocol.error", "code": "unsupported_protocol_version"})
                await ws.close()
                return ws
            await ws.send_json({
                "type": "hello",
                "protocolVersion": 3,
                "clientId": "ctl-v3",
                "capabilities": {"directAudio": True, "directVideo": True},
                "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            })
            await ws.close()
            return ws

        async def media(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            attach = await ws.receive_json()
            media_seen_json.append(attach)
            if 3 not in (attach.get("supportedProtocolVersions") or []):
                await ws.send_json({"type": "protocol.error", "code": "unsupported_protocol_version"})
                await ws.close()
                return ws
            await ws.send_json({
                "type": "media.ready",
                "protocolVersion": 3,
                "sendTracks": [
                    {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                    {"media": "video", "id": 65537, "generation": 1, "direction": "send",
                     "format": {"codec": "h265", "mode": "passthrough"}},
                ],
                "receiveTracks": [
                    {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                ],
            })
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    media_seen_json.append(json.loads(msg.data))
                elif msg.type == WSMsgType.BINARY:
                    media_seen_bin.append(msg.data)
                    frame = decode_wxcm_frame(msg.data)
                    assert frame is not None
                    # Send a video frame first, then echo PCM back on receive track 2
                    await ws.send_bytes(encode_wxcm_frame(
                        65538, 1, b"\xff\xd8\xff\xd9", kind=WXCM_KIND_JPEG, flags=1, sequence=1,
                    ))
                    await ws.send_bytes(encode_wxcm_frame(
                        2, 1, frame["payload"], kind=WXCM_KIND_PCM_S16LE, sequence=1, timestamp_micros=20_000,
                    ))
                    await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/socket", control)
        app.router.add_get("/v1/accounts/acc1/calls/{call}/media", media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        wx = WeChatClient(f"http://127.0.0.1:{port}", "tok", "acc1")
        try:
            ctl_sock, hello = await wx.calls_socket()
            self.assertEqual(hello["protocolVersion"], 3)
            self.assertEqual(ctl_sock.protocol_version, 3)
            self.assertEqual(control_seen[0]["supportedProtocolVersions"], [3, 4])
            await ctl_sock.close()

            msock, ready = await wx.call_media("c1", "ctl-v3", "own-1")
            self.assertEqual(ready["protocolVersion"], 3)
            self.assertEqual(msock.protocol_version, 3)
            self.assertEqual(media_seen_json[0]["supportedProtocolVersions"], [3, 4])
            self.assertNotIn("mediaSync", media_seen_json[0])
            await msock.send_json({"type": "track.start", "trackId": 1, "generation": 1})
            pcm = bytes(range(256)) * 5  # 1280 bytes (> 125-byte WS header threshold)
            await msock.send_bytes(encode_wxcm_frame(1, 1, pcm, sequence=1, timestamp_micros=0))

            events = [ev async for ev in msock.events()]
            await msock.close()
            self.assertEqual(media_seen_json[1], {"type": "track.start", "trackId": 1, "generation": 1})
            self.assertEqual(len(media_seen_bin), 1)
            audio_evs = [e for e in events if e.get("type") == "audio.chunk"]
            self.assertEqual(len(audio_evs), 1)
            self.assertEqual(audio_evs[0]["trackId"], 2)
            self.assertEqual(audio_evs[0]["pcm"], pcm)
        finally:
            await wx.close()
            await runner.cleanup()

    async def test_control_and_media_socket_v4_negotiation_keeps_wxcm_v3_and_omits_media_sync(self):
        from bridge.wechat import (
            WXCM_KIND_H264,
            WXCM_KIND_PCM_S16LE,
            WXCM_VERSION,
            decode_wxcm_frame,
            encode_wxcm_frame,
        )

        self.assertEqual(WXCM_VERSION, 3)
        control_seen: list[dict] = []
        media_seen_json: list[dict] = []
        media_seen_bin: list[bytes] = []

        async def control(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json()
            control_seen.append(hello)
            versions = hello.get("supportedProtocolVersions") or []
            picked = 4 if 4 in versions else 3
            await ws.send_json({
                "type": "hello",
                "protocolVersion": picked,
                "clientId": "ctl-v4",
                "capabilities": {"directAudio": True, "directVideo": True},
                "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            })
            await ws.close()
            return ws

        async def media(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            attach = await ws.receive_json()
            media_seen_json.append(attach)
            versions = attach.get("supportedProtocolVersions") or []
            picked = 4 if 4 in versions else 3
            await ws.send_json({
                "type": "media.ready",
                "protocolVersion": picked,
                "sendTracks": [
                    {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                    {"media": "video", "id": 65537, "generation": 1, "direction": "send", "active": True,
                     "format": {"codec": "h264", "mode": "passthrough"}},
                ],
                "receiveTracks": [
                    {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                ],
            })
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    media_seen_json.append(json.loads(msg.data))
                elif msg.type == WSMsgType.BINARY:
                    media_seen_bin.append(msg.data)
                    frame = decode_wxcm_frame(msg.data)
                    assert frame is not None
                    await ws.send_bytes(encode_wxcm_frame(
                        2, 1, frame["payload"], kind=WXCM_KIND_PCM_S16LE, sequence=1, timestamp_micros=20_000,
                    ))
                    await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/socket", control)
        app.router.add_get("/v1/accounts/acc1/calls/{call}/media", media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        wx = WeChatClient(f"http://127.0.0.1:{port}", "tok", "acc1")
        try:
            ctl_sock, hello = await wx.calls_socket()
            self.assertEqual(control_seen[0]["supportedProtocolVersions"], [3, 4])
            self.assertEqual(hello["protocolVersion"], 4)
            self.assertEqual(ctl_sock.protocol_version, 4)
            await ctl_sock.close()

            msock, ready = await wx.call_media("c1", "ctl-v4", "own-1")
            self.assertEqual(media_seen_json[0]["supportedProtocolVersions"], [3, 4])
            self.assertNotIn("mediaSync", media_seen_json[0])
            self.assertEqual(ready["protocolVersion"], 4)
            self.assertEqual(msock.protocol_version, 4)

            await msock.send_json({"type": "track.start", "trackId": 1, "generation": 1})
            raw_v = encode_wxcm_frame(65537, 1, b"\x00\x00\x00\x01\x65idr", kind=WXCM_KIND_H264, flags=1, sequence=1)
            self.assertEqual(raw_v[4], 3)  # WXCM binary framing version stays 3 on protocol v4
            pcm = b"\x01\x02" * 320
            raw_a = encode_wxcm_frame(1, 1, pcm, sequence=1, timestamp_micros=0)
            self.assertEqual(raw_a[4], 3)
            await msock.send_bytes(raw_a)

            events = [ev async for ev in msock.events()]
            await msock.close()
            self.assertEqual(len(media_seen_bin), 1)
            self.assertEqual(media_seen_bin[0][4], 3)
            audio_evs = [e for e in events if e.get("type") == "audio.chunk"]
            self.assertEqual(len(audio_evs), 1)
            self.assertEqual(audio_evs[0]["pcm"], pcm)
        finally:
            await wx.close()
            await runner.cleanup()


class CallWebV3Tests(unittest.IsolatedAsyncioTestCase):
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
        self.daemon = FakeDaemon()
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
        self.b.owner_id = 999
        await self.b.wx.resolve_account()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        self.media = _FakeV3MediaSocket()

        async def call_media(call_id, client_id, owner_token, timeout=10.0):
            return self.media, {
                "type": "media.ready",
                "protocolVersion": 3,
                "sendTracks": [
                    {"media": "video", "id": 65537, "generation": 1, "direction": "send",
                     "format": {"codec": "h264", "mode": "transcoded"}},
                    {"media": "audio", "id": 1, "generation": 1, "direction": "send",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                ],
                "receiveTracks": [
                    {"media": "audio", "id": 2, "generation": 1, "direction": "receive",
                     "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}},
                ],
            }

        self.b.wx.call_media = call_media
        await self.b.web_app.start()
        self.http = aiohttp.ClientSession()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-v3", "conferenceInvitations": [],
            "capabilities": {"directAudio": True, "directVideo": True, "conferenceJoin": True, "conferenceAudio": True},
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
        })

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _page(self, token: str):
        ws = await self.http.ws_connect(self.base + "/ws")
        await ws.send_json({"type": "auth", "token": token, "initData": ""})
        return ws

    async def _until(self, cond, timeout: float = 2.0):
        for _ in range(int(timeout / 0.01)):
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met")

    async def _answer_voice_call(self, call_id: str = "v3-call-1"):
        self.daemon.add_thread("wxid_alice", "Alice")

        async def on_cmd(cmd):
            if cmd["type"] == "call.answer":
                async def connected():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({"type": "call.state", "call": {
                        "callId": call_id, "revision": 3, "kind": "direct", "callType": "voice",
                        "direction": "incoming", "state": "connected", "ownedByThisClient": True}})
                asyncio.create_task(connected())
                return {"type": "command.result", "status": "accepted", "callId": call_id, "ownerToken": "own-v3"}
            return None

        self.sock.on_command = on_cmd
        await self.b.handle_call_event({"type": "call.offered", "offer": {
            "callId": call_id, "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"}})
        msg = self.b.bot.sent[-1]
        token = _button_urls(msg)[0].rsplit("/", 1)[1]
        ws = await self._page(token)
        # consume initial ringing state
        await asyncio.wait_for(ws.receive_json(), timeout=2)
        await ws.send_json({"type": "answer"})
        while True:
            st = await asyncio.wait_for(ws.receive_json(), timeout=2)
            if st.get("type") == "state" and st.get("phase") == "active":
                break
        return ws

    async def test_v3_audio_relay_uses_track_start_and_binary_wxcm_frames(self):
        from bridge.wechat import WXCM_KIND_PCM_S16LE, decode_wxcm_frame

        ws = await self._answer_voice_call()
        try:
            # Must use v3 track.start for audio track 1 (ignoring video send track 65537)
            self.assertEqual(self.media.sent_json[0], {"type": "track.start", "trackId": 1, "generation": 1})

            # Page -> daemon: two consecutive PCM chunks become binary WXCM frames with strictly increasing seq & ts
            pcm1 = struct.pack("<320h", *([100] * 320))  # 20ms @ 16kHz = 640 bytes
            pcm2 = struct.pack("<320h", *([-100] * 320))
            await ws.send_bytes(pcm1)
            await ws.send_bytes(pcm2)
            await self._until(lambda: len(self.media.sent_bytes) >= 2)
            f1 = decode_wxcm_frame(self.media.sent_bytes[0])
            f2 = decode_wxcm_frame(self.media.sent_bytes[1])
            assert f1 is not None and f2 is not None
            self.assertEqual((f1["kind"], f1["flags"], f1["trackId"], f1["generation"]), (WXCM_KIND_PCM_S16LE, 0, 1, 1))
            self.assertEqual(f1["payload"], pcm1)
            self.assertEqual(f2["payload"], pcm2)
            self.assertGreater(f2["sequence"], f1["sequence"])
            self.assertGreater(f2["timestampMicros"], f1["timestampMicros"])
            self.assertEqual(f2["timestampMicros"] - f1["timestampMicros"], 20_000)

            # Daemon -> page: v3 audio.chunk carries raw `pcm` bytes (no base64)
            rx_pcm = b"\x11\x00\x22\x00"
            self.media.queue.put_nowait({"type": "audio.chunk", "trackId": 2, "generation": 1, "pcm": rx_pcm})
            got = None
            while got is None:
                m = await asyncio.wait_for(ws.receive(), timeout=2)
                if m.type == WSMsgType.BINARY:
                    got = m.data
            self.assertEqual(got, struct.pack("<I", 2) + rx_pcm)

            # Video track.updated must NOT touch audio send generation; audio track.updated sends track.start
            await self.b.handle_call_event({"type": "track.updated", "callId": "v3-call-1", "track": {
                "media": "video", "id": 65537, "generation": 2, "direction": "send"}})
            self.assertEqual(len(self.media.sent_json), 1)
            await self.b.handle_call_event({"type": "track.updated", "callId": "v3-call-1", "track": {
                "media": "audio", "id": 1, "generation": 2, "direction": "send",
                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}})
            self.assertEqual(self.media.sent_json[-1], {"type": "track.start", "trackId": 1, "generation": 2})

            # Next PCM frame carries generation 2
            await ws.send_bytes(pcm1)
            await self._until(lambda: len(self.media.sent_bytes) >= 3)
            f3 = decode_wxcm_frame(self.media.sent_bytes[2])
            assert f3 is not None
            self.assertEqual(f3["generation"], 2)
        finally:
            await ws.close()

    async def test_media_close_racing_before_call_ended_does_not_report_disconnect(self):
        from bridge.webapp import calls as callweb

        self.assertGreaterEqual(callweb.MEDIA_CLOSE_GRACE_SECONDS, 5.0)
        ws = await self._answer_voice_call("race-call-1")
        try:
            before_sent = len(self.b.bot.sent)
            before_cmds = len(self.sock.commands)
            with mock.patch.object(callweb, "MEDIA_CLOSE_GRACE_SECONDS", 0.2):
                # Media socket ends slightly before call.state(ended) arrives
                self.media.queue.put_nowait(None)
                await asyncio.sleep(0.03)
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": "race-call-1", "revision": 4, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended", "ownedByThisClient": True}})
                await self._until(lambda: not self.b.web_app.has_session("race-call-1"))
            # Neither an error message nor a spurious hangup was sent
            new_texts = [m.text for m in self.b.bot.sent[before_sent:]]
            self.assertFalse(any("通话音频连接已断开" in t for t in new_texts), new_texts)
            new_cmds = [c["type"] for c in self.sock.commands[before_cmds:]]
            self.assertNotIn("call.hangup", new_cmds)
        finally:
            await ws.close()

    async def test_media_close_without_call_ended_reports_disconnect_and_hangs_up(self):
        from bridge.webapp import calls as callweb

        ws = await self._answer_voice_call("drop-call-1")
        try:
            before_sent = len(self.b.bot.sent)
            with mock.patch.object(callweb, "MEDIA_CLOSE_GRACE_SECONDS", 0.05):
                self.media.queue.put_nowait(None)
                await self._until(lambda: any(c["type"] == "call.hangup" for c in self.sock.commands))
            new_texts = [m.text for m in self.b.bot.sent[before_sent:]]
            self.assertTrue(any("通话音频连接已断开" in t for t in new_texts), new_texts)
        finally:
            await ws.close()


class WeComExternalGroupAndMediaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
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

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _event(self, mid: str, thread: str, origin: str = "live", direction: str = "incoming"):
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": mid, "threadId": thread, "origin": origin, "direction": direction},
        })

    async def test_im_chatroom_recognized_as_group_across_core_contacts_and_groups(self):
        from bridge.wechat import is_group_id
        from tests.fakes import tg_event

        room = "12345@im.chatroom"
        self.assertTrue(is_group_id(room))
        self.assertTrue(is_group_id("999@chatroom"))
        self.assertFalse(is_group_id("wxid_alice"))
        self.assertFalse(is_group_id("10001@openim"))
        self.assertFalse(is_group_id(""))

        self.daemon.add_thread(room, "外部客户群", kind="group")
        self.daemon.group_members[room] = [
            {"id": "wxid_alice", "roomDisplayName": "Alice群名", "mentionName": "Alice群名",
             "displayName": "Alice群名", "nickname": "Alice"},
            {"id": "10001@openim", "displayName": "企微同事", "mentionName": "企微同事"},
        ]
        self.daemon.groups[room] = {
            "id": room, "name": "外部客户群", "displayName": "外部客户群",
            "ownerId": "10001@openim", "administratorIds": [], "muted": False, "isInGroup": True,
        }
        self.daemon.add_message("im1", room, "hello", sender="wxid_alice")
        await self._event("im1", room)

        # Sender name came from group_member lookup, not raw wxid
        self.assertIn("<b>Alice群名</b>", self.b.bot.sent[-1].text)
        chat = self.b.store.chat_for_thread(room)
        assert chat is not None

        # @mention in Telegram resolves against @im.chatroom members
        await self.b.on_tg_message(tg_event(chat, 10, "@Alice群名 收到"))
        self.assertEqual(self.daemon.sends[-1][0]["text"], "@Alice群名\u2005收到")
        self.assertEqual(self.daemon.sends[-1][0]["mentions"], {
            "all": False,
            "userIds": ["wxid_alice"],
            "positions": [{"start": 0, "end": 9, "index": 0}],
        })

        # /members works in @im.chatroom
        await self.b.on_tg_message(tg_event(chat, 11, "/members"))
        self.assertIn("Alice群名", self.b.bot.sent[-1].text)
        self.assertIn("企微同事", self.b.bot.sent[-1].text)

        # /contact and /remark treat @im.chatroom as a group chat (and reject WeCom group remark cleanly)
        card_text, _ = await self.b.contact_card(room)
        self.assertIn("微信群聊", card_text)
        await self.b.cmd_remark(chat, 12, room, "新备注")
        self.assertIn("只支持普通微信群", self.b.bot.sent[-1].text)

        # /group treats @im.chatroom as a group chat (renders group card, not "这是单聊")
        await self.b.on_group_command(chat, 13, room, "/group", "")
        self.assertIn("外部客户群", self.b.bot.sent[-1].text)
        self.assertNotIn("这是单聊", self.b.bot.sent[-1].text)

        # _set_self_wxid ignores @im.chatroom ids
        self.b._self_wxid = ""
        self.b._set_self_wxid(room)
        self.assertEqual(self.b._self_wxid, "")

        # _friend_candidates excludes @im.chatroom threads
        self.daemon.add_thread("wxid_friend", "Friend", kind="direct")
        cands, _ = await self.b._friend_candidates("", set())
        self.assertNotIn(room, [c["id"] for c in cands])

    def test_wecom_tp_media_error_reasons(self):
        from bridge.core import MEDIA_REASONS, _media_failure_text

        for code in (
            "tp_media_source_not_allowed",
            "tp_media_dns_failed",
            "tp_media_dns_not_public",
            "tp_media_size_limit",
            "tp_media_encoding_refused",
            "tp_media_fetch_failed",
            "unsupported_media_variant",
        ):
            self.assertIn(code, MEDIA_REASONS)
            rendered = _media_failure_text({"type": 3, "threadId": "12345@im.chatroom", "senderId": "10001@openim"}, code)
            self.assertNotIn(code, rendered)


class BigXmlAndMessageUpdatedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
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

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_unexpanded_49_40_renders_friendly_fallback_and_quotes(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message(
            "big_preview", "wxid_bob",
            "[Chat History] Chat History for Team\nAlice: first line\n[Chat History unavailable]",
            type_=49, appMessageType=40,
        )
        self.daemon.add_message(
            "big_bare", "wxid_bob", "[Chat History unavailable]",
            type_=49, appMessageType=40,
        )
        self.daemon.add_message(
            "big_null", "wxid_bob", None,
            type_=49, appMessageType=40,
        )
        for mid in ("big_preview", "big_bare", "big_null"):
            await self.b.handle_event({
                "cursor": "1", "kind": "message.committed",
                "data": {"messageId": mid, "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
            })

        preview, bare, null_msg = (m.text for m in self.b.bot.sent[-3:])
        self.assertTrue(preview.startswith("📜 聊天记录\n"), preview)
        self.assertIn("Chat History for Team", preview)
        self.assertIn("Alice: first line", preview)
        self.assertNotIn("[Chat History unavailable]", preview)
        self.assertIn("暂不可用", preview)

        self.assertTrue(bare.startswith("📜 聊天记录"), bare)
        self.assertNotIn("[Chat History unavailable]", bare)
        self.assertIn("暂不可用", bare)

        self.assertTrue(null_msg.startswith("📜 聊天记录"), null_msg)
        self.assertNotIn("49/40", null_msg)

        # Quote rendering for 49:40 uses [聊天记录] instead of ellipsis
        self.assertEqual(
            self.b._quote_inline_text({"senderName": "Bob", "type": 49, "appMessageType": 40}),
            "[聊天记录]",
        )
        self.assertIn(
            "聊天记录",
            self.b._quote_msg_summary({"type": 49, "appMessageType": 40, "body": "[Chat History unavailable]"}),
        )

    async def test_message_updated_edits_placeholder_in_place_preserving_group_header(self):
        room = "room@chatroom"
        self.daemon.add_thread(room, "Team", kind="group")
        self.daemon.group_members[room] = [{"id": "wxid_alice", "displayName": "Alice"}]
        self.daemon.add_message(
            "big1", room,
            "[Chat History] Team\n[Chat History unavailable]",
            type_=49, appMessageType=40, sender="wxid_alice", server="9001",
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "big1", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        sent_before = len(self.b.bot.sent)
        placeholder = self.b.bot.sent[-1]
        self.assertIn("<b>Alice</b>：", placeholder.text)
        self.assertIn("暂不可用", placeholder.text)

        # Daemon background retry succeeds and rewrites the message to 49:19 with structured chatHistory, then emits message.updated
        self.daemon.add_message(
            "big1", room,
            "[Chat History] Team\nAlice: Full message one\nBob: Full message two",
            type_=49, appMessageType=19, sender="wxid_alice", server="9001",
            chatHistory={
                "title": "Team",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "Alice", "text": "Full message one"},
                    {"id": "1", "kind": "text", "senderName": "Bob", "text": "Full message two"},
                ],
            },
        )
        await self.b.handle_event({
            "cursor": "2", "kind": "message.updated",
            "data": {
                "messageId": "big1", "threadId": room,
                "origin": "live", "direction": "incoming", "change": "chat_history_expanded",
            },
        })
        # Edited in place; no duplicate message sent
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertEqual(len(self.b.bot.edited), 1)
        self.assertIn("<b>Alice</b>：", placeholder.text)
        self.assertIn("📜 聊天记录", placeholder.text)
        self.assertIn("Full message one", placeholder.text)
        self.assertIn("Full message two", placeholder.text)
        self.assertNotIn("暂不可用", placeholder.text)

    async def test_message_updated_overflow_edits_first_and_appends_followup_chunks(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message(
            "big_long", "wxid_bob", "[Chat History unavailable]",
            type_=49, appMessageType=40, server="9002",
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "big_long", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        first = self.b.bot.sent[-1]
        sent_before = len(self.b.bot.sent)

        long_a = "A" * 2500
        long_b = "B" * 2500
        self.daemon.add_message(
            "big_long", "wxid_bob", f"{long_a}\n{long_b}",
            type_=49, appMessageType=19, server="9002",
            chatHistory={
                "title": "聊天记录",
                "truncated": False,
                "items": [
                    {"id": "0", "kind": "text", "senderName": "Bob", "text": long_a},
                    {"id": "1", "kind": "text", "senderName": "Bob", "text": long_b},
                ],
            },
        )
        await self.b.handle_event({
            "cursor": "2", "kind": "message.updated",
            "data": {"messageId": "big_long", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.edited), 1)
        self.assertIn("AAAA", first.text)
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        followup = self.b.bot.sent[-1]
        self.assertIn("BBBB", followup.text)
        self.assertEqual(followup.kwargs.get("reply_to"), first.id)

        # Replay of the same message.updated (Telegram returns MessageNotModifiedError) must NOT duplicate overflow chunks
        from telethon import errors as tg_errors

        async def not_modified(*args, **kw):
            raise tg_errors.MessageNotModifiedError(request=None)

        self.b.bot.edit_message = not_modified
        await self.b.handle_event({
            "cursor": "2", "kind": "message.updated",
            "data": {"messageId": "big_long", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)

    async def test_message_updated_for_unforwarded_message_is_ignored(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("unseen", "wxid_bob", "Expanded text", type_=49, appMessageType=19)
        await self.b.handle_event({
            "cursor": "1", "kind": "message.updated",
            "data": {"messageId": "unseen", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(self.b.bot.sent, [])
        self.assertEqual(self.b.bot.edited, [])


def _minimal_wav(frames: int = 320, sample_rate: int = 16000) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{frames}h", *([1000, -1000] * (frames // 2))))
    return buf.getvalue()


class VoiceAndMediaV31Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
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
        self.b.wx._read_retry_delays = (0.0, 0.0)
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.owner_id = 999
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    def test_v31_media_error_reasons_render_friendly_chinese(self):
        from bridge.core import MEDIA_REASONS, _media_failure_text

        for code in (
            "media_processing_failed",
            "voice_cancelled",
            "media_cancelled",
            "media_queue_full",
            "media_job_not_retryable",
        ):
            self.assertIn(code, MEDIA_REASONS)
            rendered = _media_failure_text({"type": 34, "threadId": "wxid_bob", "senderId": "wxid_bob"}, code)
            self.assertNotIn(code, rendered)
            self.assertIn("语音", rendered)

    async def test_media_transfer_retries_on_503_media_queue_full_and_does_not_retry_410(self):
        wav = _minimal_wav()
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("v_qfull", "wxid_bob", "", type_=34)
        self.daemon.media["v_qfull"] = [{
            "id": "va_qfull", "kind": "voice", "variant": "normal", "state": "not_cached",
            "contentType": "audio/wav", "advertisedByteLength": len(wav), "filename": "v.wav",
        }]
        self.daemon.media_bytes["va_qfull"] = (wav, "audio/wav")

        queue_full_left = [2]
        orig_handler = self.daemon.handler

        def wrapped(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/messages/v_qfull/media-transfers"):
                if queue_full_left[0] > 0:
                    queue_full_left[0] -= 1
                    return httpx.Response(503, json={"error": {"code": "media_queue_full", "retryable": True}})
            if request.method == "POST" and request.url.path.endswith("/messages/v_cancel410/media-transfers"):
                return httpx.Response(410, json={"error": {"code": "voice_cancelled", "retryable": False}})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(wrapped),
            headers={"Authorization": "Bearer secret-token"},
        )

        # 2 transient 503 media_queue_full responses -> 3rd attempt succeeds
        res = await self.b.wx.download_media(self.daemon.messages["v_qfull"], 10 * 1024 * 1024)
        self.assertNotIsInstance(res, str)
        self.assertEqual(queue_full_left[0], 0)
        self.assertEqual(len(self.daemon.media_transfers), 1)

        # 410 voice_cancelled is terminal and never retried
        self.daemon.add_message("v_cancel410", "wxid_bob", "", type_=34)
        self.daemon.media["v_cancel410"] = []
        cancel_attempts = [0]

        def wrapped_410(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/messages/v_cancel410/media-transfers"):
                cancel_attempts[0] += 1
                return httpx.Response(410, json={"error": {"code": "voice_cancelled", "retryable": False}})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(wrapped_410),
            headers={"Authorization": "Bearer secret-token"},
        )
        with self.assertRaises(WeChatError) as ctx:
            await self.b.wx.download_media(self.daemon.messages["v_cancel410"], 10 * 1024 * 1024)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (410, "voice_cancelled"))
        self.assertEqual(cancel_attempts[0], 1)

    async def test_cancelled_asset_skips_media_transfer_and_returns_cancel_code(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("v_cancelled", "wxid_bob", "", type_=34)
        self.daemon.media["v_cancelled"] = [{
            "id": "va_can", "kind": "voice", "variant": "normal", "state": "cancelled",
            "contentType": "audio/wav",
        }]
        self.daemon.add_message("img_cancelled", "wxid_bob", "", type_=3)
        self.daemon.media["img_cancelled"] = [{
            "id": "ia_can", "kind": "image", "variant": "original", "state": "cancelled",
            "contentType": "image/jpeg",
        }]

        res_v = await self.b.wx.download_media(self.daemon.messages["v_cancelled"], 10 * 1024 * 1024)
        res_i = await self.b.wx.download_media(self.daemon.messages["img_cancelled"], 10 * 1024 * 1024)
        self.assertEqual(res_v, "voice_cancelled")
        self.assertEqual(res_i, "media_cancelled")
        self.assertEqual(self.daemon.media_transfers, [])

    async def test_voice_download_failure_logs_structured_diagnostics(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("v_diag", "wxid_bob", "", type_=34)
        self.daemon.media["v_diag"] = [{
            "id": "va_diag", "kind": "voice", "variant": "normal", "state": "not_cached",
            "contentType": "audio/wav", "advertisedByteLength": 2048,
        }]
        diag = {
            "stage": "decode", "transport": "cgi128", "fallback": True,
            "completedBytes": 1024, "chunkCount": 2, "xmlFormat": 4, "reason": "media_processing_failed",
        }
        orig_handler = self.daemon.handler

        def wrapped(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/messages/v_diag/media-transfers"):
                self.daemon.transfer_jobs["dljob-diag"] = {
                    "id": "dljob-diag",
                    "state": "failed",
                    "reason": "media_processing_failed",
                    "result": {"voiceDownloadFailure": diag},
                }
                return httpx.Response(202, json={"id": "dljob-diag", "state": "queued"})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(wrapped),
            headers={"Authorization": "Bearer secret-token"},
        )
        with self.assertLogs("wechat", level="INFO") as logs:
            res = await self.b.wx.download_media(self.daemon.messages["v_diag"], 10 * 1024 * 1024)
        self.assertEqual(res, "media_processing_failed")
        self.assertTrue(any("voiceDownloadFailure" in ln or "cgi128" in ln for ln in logs.output), logs.output)

    async def test_streaming_voice_message_updated_redelivers_failed_placeholder_and_ignores_succeeded(self):
        wav = _minimal_wav()
        self.daemon.add_thread("wxid_bob", "Bob")

        # 1) Voice initially fails on message.committed (e.g. settled before endflag=1) -> placeholder text sent
        self.daemon.add_message("v_stream", "wxid_bob", "", type_=34, server="9101")
        self.daemon.media["v_stream"] = [{
            "id": "va_stream", "kind": "voice", "variant": "normal", "state": "not_cached",
            "contentType": "audio/wav", "advertisedByteLength": len(wav), "filename": "voice.wav",
        }]
        self.daemon.transfer_fail_reasons["normal"] = "media_processing_failed"

        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "v_stream", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        placeholder = self.b.bot.sent[-1]
        self.assertIsNone(placeholder.file)
        self.assertIn("媒体解码或处理失败", placeholder.text)

        # Later endflag=1 arrives, daemon updates the message and emits message.updated -> voice now downloads
        self.daemon.transfer_fail_reasons.clear()
        self.daemon.media_bytes["va_stream"] = (wav, "audio/wav")
        with mock.patch("bridge.core.wav_to_ogg", new=mock.AsyncMock(return_value=b"OggS-fake")):
            await self.b.handle_event({
                "cursor": "2", "kind": "message.updated",
                "data": {
                    "messageId": "v_stream", "threadId": "wxid_bob",
                    "origin": "live", "direction": "incoming", "change": "voice_note_finished",
                },
            })

        # Real voice message was sent, stale placeholder was deleted and unmapped, msgmap points to new voice msg
        voice_msg = self.b.bot.sent[-1]
        self.assertIsNotNone(voice_msg.file)
        self.assertTrue(voice_msg.kwargs.get("voice_note"))
        self.assertIn(placeholder.id, self.b.bot.deleted)
        chat_id = self.b.store.chat_for_thread("wxid_bob")
        assert chat_id is not None
        self.assertEqual(self.b.store.tg_for_wx("wxid_bob", "v_stream", "9101", tg_chat=chat_id), (chat_id, voice_msg.id))

        # Replaying message.updated after voice succeeded must NOT send a duplicate voice message
        sent_count = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "3", "kind": "message.updated",
            "data": {"messageId": "v_stream", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_count)

        # 2) Voice that initially failed then gets cancelflag=1 -> edits placeholder in place to cancelled notice
        self.daemon.add_message("v_late_cancel", "wxid_bob", "", type_=34, server="9102")
        self.daemon.media["v_late_cancel"] = [{
            "id": "va_lc", "kind": "voice", "variant": "normal", "state": "not_cached",
            "contentType": "audio/wav",
        }]
        self.daemon.transfer_fail_reasons["normal"] = "media_processing_failed"
        await self.b.handle_event({
            "cursor": "4", "kind": "message.committed",
            "data": {"messageId": "v_late_cancel", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        lc_placeholder = self.b.bot.sent[-1]
        sent_before_cancel = len(self.b.bot.sent)

        self.daemon.transfer_fail_reasons.clear()
        self.daemon.media["v_late_cancel"][0]["state"] = "cancelled"
        await self.b.handle_event({
            "cursor": "5", "kind": "message.updated",
            "data": {"messageId": "v_late_cancel", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before_cancel)
        self.assertIn("对方已取消发送该语音", lc_placeholder.text)

    async def test_send_media_failure_logs_full_job_diagnostics_and_reports_chinese_reason(self):
        from bridge.wechat import Media
        from tests.fakes import tg_event

        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -501, "Bob")
        orig_handler = self.daemon.handler

        def fail_send(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/sends"):
                return httpx.Response(202, json={"id": "job-apk-1", "state": "queued", "kind": "send"})
            if request.method == "GET" and request.url.path.endswith("/jobs/job-apk-1"):
                return httpx.Response(200, json={
                    "id": "job-apk-1",
                    "kind": "send",
                    "state": "needs_review",
                    "phase": "uploading",
                    "reason": "media_processing_failed",
                    "retryable": False,
                    "attempts": 1,
                    "completedBytes": 52_428_800,
                    "totalBytes": 60_817_408,
                    "result": {"serviceStage": "large_file_upload", "serviceCode": -1},
                })
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(fail_send),
            headers={"Authorization": "Bearer secret-token"},
        )

        # Direct send_media logs full structured diagnostics even for small payloads
        with self.assertLogs("wechat", level="WARNING") as logs:
            res = await self.b.wx.send_media(
                "wxid_bob", "file", Media(b"apk-bytes", "application/vnd.android.package-archive", "app.apk"), "k-apk",
            )
        self.assertEqual(res["state"], "needs_review")
        joined = "\n".join(logs.output)
        for snippet in (
            "id=job-apk-1",
            "key=k-apk",
            "state=needs_review",
            "phase=uploading",
            "reason=media_processing_failed",
            "retryable=False",
            "attempts=1",
            "bytes=52428800/60817408",
            "large_file_upload",
        ):
            self.assertIn(snippet, joined)

        # End-to-end Telegram -> WeChat failure reports Chinese reason + raw code + needs_review hint
        ev = tg_event(-501, 42, "")
        ev.message.media = SimpleNamespace()
        ev.message.file = SimpleNamespace(
            size=9, mime_type="application/vnd.android.package-archive", name="app.apk", ext=".apk",
        )
        ev.message.photo = ev.message.sticker = ev.message.voice = None
        ev.message.gif = ev.message.video = ev.message.video_note = None
        ev.message.download_media = mock.AsyncMock(return_value=b"apk-bytes")
        with self.assertLogs("wechat", level="WARNING"):
            await self.b.on_tg_message(ev)
        alert = self.b.bot.sent[-1].text
        self.assertIn("app.apk", alert)
        self.assertIn("媒体解码或处理失败（media_processing_failed）", alert)
        self.assertIn("结果未知", alert)

    async def test_large_file_cdn_rejection_logs_service_stage_code_and_upload_failure(self):
        from bridge.wechat import Media
        from tests.fakes import tg_event

        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -502, "Bob")
        orig_handler = self.daemon.handler

        def reject_large_upload(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/sends"):
                return httpx.Response(202, json={"id": "job-large-1", "state": "queued", "kind": "send"})
            if request.method == "GET" and request.url.path.endswith("/jobs/job-large-1"):
                return httpx.Response(200, json={
                    "id": "job-large-1",
                    "kind": "send",
                    "state": "failed",
                    "phase": "uploading",
                    "reason": "media_service_rejected",
                    "serviceStage": "large_file_upload",
                    "serviceCode": -5103059,
                    "retryable": False,
                    "attempts": 2,
                    "completedBytes": 26_214_400,
                    "totalBytes": 52_428_800,
                    "result": {
                        "cdnUploadFailure": {
                            "phase": "uploadblock",
                            "block": 2,
                            "attempts": 1,
                            "retriedServerErrors": 0,
                            "cause": "rejected",
                        },
                    },
                })
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(reject_large_upload),
            headers={"Authorization": "Bearer secret-token"},
        )

        with self.assertLogs("wechat", level="WARNING") as logs:
            res = await self.b.wx.send_media(
                "wxid_bob", "video", Media(b"video-bytes", "video/mp4", "clip.mp4"), "k-large",
            )
        self.assertEqual(res["state"], "failed")
        joined = "\n".join(logs.output)
        for snippet in (
            "id=job-large-1",
            "key=k-large",
            "reason=media_service_rejected",
            "serviceStage=large_file_upload",
            "serviceCode=-5103059",
            '"cdnUploadFailure":{"phase":"uploadblock","block":2',
        ):
            self.assertIn(snippet, joined)

        ev = tg_event(-502, 43, "")
        ev.message.media = SimpleNamespace()
        ev.message.file = SimpleNamespace(size=11, mime_type="video/mp4", name="clip.mp4", ext=".mp4")
        ev.message.photo = ev.message.sticker = ev.message.voice = ev.message.gif = ev.message.video_note = None
        ev.message.video = True
        ev.message.download_media = mock.AsyncMock(return_value=b"video-bytes")
        with self.assertLogs("wechat", level="WARNING"):
            await self.b.on_tg_message(ev)
        alert = self.b.bot.sent[-1].text
        self.assertIn("微信媒体服务拒绝请求（media_service_rejected）", alert)


class MessageSummaryV34Tests(unittest.IsolatedAsyncioTestCase):
    """Tests for agent-wechat 3.4.0 structured MessageSummary and embeddedSummary rendering."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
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

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    def test_contact_card_call_and_readonly_app_summaries_override_english_fallbacks(self):
        from bridge.formatting import format_wx_body

        # 1) All 5 contact card kinds (42, 66, 67)
        personal = format_wx_body({
            "type": 42,
            "body": "[Shared contact]\nAlice",
            "summary": {
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Alice",
                "username": "wxid_alice",
                "alias": "alice_wx",
            },
        })
        self.assertIn("🪪 <b>个人名片</b>", personal)
        self.assertIn("<b>Alice</b>", personal)
        self.assertIn("微信号：<code>alice_wx</code>", personal)
        self.assertNotIn("[Shared contact]", personal)
        self.assertNotIn("wxid_alice", personal)

        oa = format_wx_body({
            "type": 42,
            "body": "[Shared contact]\n微信安全中心",
            "summary": {
                "kind": "contact_card",
                "cardKind": "official_account",
                "nickname": "微信安全中心",
                "username": "gh_123456",
                "verified": True,
                "certInfo": "腾讯科技（深圳）有限公司",
            },
        })
        self.assertIn("📰 <b>公众号名片</b> · 已认证", oa)
        self.assertIn("认证：腾讯科技（深圳）有限公司", oa)
        self.assertIn("账号：<code>gh_123456</code>", oa)

        wecom = format_wx_body({
            "type": 66,
            "body": "[Shared contact]\n张三",
            "summary": {
                "kind": "contact_card",
                "cardKind": "wecom",
                "nickname": "张三",
                "username": "10001@openim",
                "organization": "腾讯科技",
            },
        })
        self.assertIn("🏢 <b>企业微信名片</b>", wecom)
        self.assertIn("企业：腾讯科技", wecom)
        self.assertIn("账号：<code>10001@openim</code>", wecom)

        kefu = format_wx_body({
            "type": 67,
            "body": "[Shared contact]\n官方客服",
            "summary": {
                "kind": "contact_card",
                "cardKind": "customer_support",
                "nickname": "官方客服",
                "username": "kf_01@kefu.openim",
            },
        })
        self.assertIn("🎧 <b>企业微信客服名片</b>", kefu)
        self.assertIn("<b>官方客服</b>", kefu)

        photo_acc = format_wx_body({
            "type": 42,
            "body": "[Shared contact]\n光影集",
            "summary": {"kind": "contact_card", "cardKind": "photo_account", "nickname": "光影集"},
        })
        self.assertIn("🖼️ <b>图片号名片</b>", photo_acc)

        # Legacy < 3.4.0 fallback for type 67 without body/summary
        self.assertEqual(format_wx_body({"type": 67, "body": ""}), "[暂不支持的微信消息：企业微信客服名片 (67)]")

        # 2) VoIP call records (50)
        vcall = format_wx_body({
            "type": 50,
            "body": "[Video call]\nDuration 02:14",
            "summary": {"kind": "call", "media": "video", "outcome": "connected", "durationSeconds": 134},
        })
        self.assertEqual(vcall, "📹 <b>视频通话</b>：通话时长 2:14")

        acall_cancel = format_wx_body({
            "type": 50,
            "body": "[Voice call]\nCall canceled by other user",
            "summary": {"kind": "call", "media": "voice", "outcome": "canceled_by_peer"},
        })
        self.assertEqual(acall_cancel, "📞 <b>语音通话</b>：对方已取消")

        acall_display = format_wx_body({
            "type": 50,
            "body": "[Voice call]\n通话中断",
            "summary": {"kind": "call", "media": "voice", "outcome": "unknown", "displayText": "通话中断"},
        })
        self.assertEqual(acall_display, "📞 <b>语音通话</b>：通话中断")

        # 3) Note (49/24), Mini Program (49/33 & 36), Channels Live (49/63)
        note = format_wx_body({
            "type": 49, "appMessageType": 24,
            "body": "[Note]\n采购清单\n牛奶、面包[微笑]",
            "summary": {"kind": "note", "title": "采购清单", "excerpt": "牛奶、面包[微笑]"},
        })
        self.assertIn("📝 <b>收藏笔记</b>", note)
        self.assertIn("<b>采购清单</b>", note)
        self.assertIn("牛奶、面包🙂", note)
        self.assertNotIn("[Note]", note)

        mp_card = format_wx_body({
            "type": 49, "appMessageType": 33,
            "body": "[Mini Program]\n顺丰速运",
            "summary": {"kind": "mini_program", "appName": "顺丰速运", "title": "顺丰速运", "isProfileCard": True},
        })
        self.assertEqual(mp_card, "🧩 <b>小程序名片 · 顺丰速运</b>")

        mp_page = format_wx_body({
            "type": 49, "appMessageType": 36,
            "body": "[Mini Program]\n美团外卖\n点餐立减",
            "summary": {
                "kind": "mini_program",
                "appName": "美团外卖",
                "title": "周末拼好饭",
                "description": "点餐立减",
                "isProfileCard": False,
            },
        })
        self.assertEqual(mp_page, "🧩 <b>小程序 · 美团外卖</b>\n周末拼好饭\n点餐立减")

        live = format_wx_body({
            "type": 49, "appMessageType": 63,
            "body": "[Channels Live]\n央视新闻\n晚间播报",
            "summary": {"kind": "channels_live", "hostName": "央视新闻", "title": "晚间播报", "liveStatus": "live"},
        })
        self.assertEqual(live, "🔴 <b>视频号直播 · 央视新闻</b>（直播中）\n晚间播报")

        # 4) Transfer (49/2000), Red Packet & Split Bill (49/2001), Notices (17/74/87), Unknown kind
        tx_in = format_wx_body({
            "type": 49, "appMessageType": 2000, "direction": "incoming",
            "body": "[Transfer]\n￥88.00 · Pending\nLunch",
            "summary": {
                "kind": "transfer", "status": "pending", "amountText": "￥88.00", "memo": "Lunch", "isGroup": False,
            },
        })
        self.assertEqual(tx_in, "💸 <b>微信转账 · ￥88.00</b>（待收款）\n说明：Lunch")

        tx_out = format_wx_body({
            "type": 49, "appMessageType": 2000, "direction": "outgoing",
            "body": "[Transfer]\n￥88.00 · Pending",
            "summary": {"kind": "transfer", "status": "pending", "amountText": "￥88.00", "isGroup": False},
        })
        self.assertEqual(tx_out, "💸 <b>微信转账 · ￥88.00</b>（待对方收款）")

        rp = format_wx_body({
            "type": 49, "appMessageType": 2001,
            "body": "[Red Packet]\n恭喜发财",
            "summary": {"kind": "red_packet", "scene": "enterprise", "status": "unopened", "greeting": "恭喜发财"},
        })
        self.assertEqual(rp, "🧧 <b>企业微信红包</b>（待领取）\n恭喜发财")

        aa = format_wx_body({
            "type": 49, "appMessageType": 2001,
            "body": "[Split Bill]\n聚餐人均 50",
            "summary": {"kind": "split_bill", "title": "聚餐人均 50", "involvement": "payer"},
        })
        self.assertEqual(aa, "🧾 <b>群收款</b>（需我支付）\n聚餐人均 50")

        loc_share = format_wx_body({
            "type": 49, "appMessageType": 17,
            "body": "[Location sharing notice]\n我发起了位置共享",
            "summary": {"kind": "location_sharing", "title": "我发起了位置共享"},
        })
        self.assertEqual(loc_share, "📍 <b>实时位置共享</b>\n我发起了位置共享")

        ann = format_wx_body({
            "type": 49, "appMessageType": 87,
            "body": "[Group announcement]\n明天下午三点开会",
            "summary": {"kind": "group_announcement", "text": "明天下午三点开会"},
        })
        self.assertEqual(ann, "📢 <b>群公告</b>\n明天下午三点开会")

        unknown = format_wx_body({
            "type": 49, "appMessageType": 9999,
            "body": "[Future widget]\nHello",
            "summary": {"kind": "future_widget", "title": "Hello"},
        })
        self.assertEqual(unknown, "[Future widget]\nHello")

    async def test_group_targeted_payment_names_message_updated_and_embedded_summary_quotes(self):
        room = "room_pay@chatroom"
        self.b._self_wxid = "wxid_me"
        self.daemon.add_thread(room, "聚餐群", kind="group")
        self.daemon.group_members[room] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob群昵称"},
        ]

        # 1) Exclusive red packet targeting me -> resolves "我" in text summary fallback
        with mock.patch("bridge.cards.render_red_packet_card", return_value=None), \
             mock.patch("bridge.cards.render_transfer_card", return_value=None):
            self.daemon.add_message(
                "rp_me", room, "[Red Packet]\n大吉大利",
                type_=49, appMessageType=2001, sender="wxid_alice", server="9501",
                summary={
                    "kind": "red_packet", "scene": "ordinary", "status": "unopened",
                    "greeting": "大吉大利", "recipientId": "wxid_me",
                },
            )
            await self.b.handle_event({
                "cursor": "1", "kind": "message.committed",
                "data": {"messageId": "rp_me", "threadId": room, "origin": "live", "direction": "incoming"},
            })
            rp_msg = self.b.bot.sent[-1]
            self.assertIn("🧧 <b>专属红包</b>（待领取）", rp_msg.text)
            self.assertIn("仅限 我 领取", rp_msg.text)

            # 2) Group transfer targeting Bob -> pre-warms Bob's group display name; then message.updated settles it
            self.daemon.add_message(
                "tx_bob", room, "[Transfer]\n￥50.00 · Pending",
                type_=49, appMessageType=2000, sender="wxid_alice", server="9502",
                summary={
                    "kind": "transfer", "status": "pending", "amountText": "￥50.00",
                    "memo": "AA", "isGroup": True, "recipientId": "wxid_bob",
                },
            )
            await self.b.handle_event({
                "cursor": "2", "kind": "message.committed",
                "data": {"messageId": "tx_bob", "threadId": room, "origin": "live", "direction": "incoming"},
            })
            tx_msg = self.b.bot.sent[-1]
            self.assertIn("💸 <b>微信转账 · ￥50.00</b>（待收款）", tx_msg.text)
            self.assertIn("收款人：Bob群昵称", tx_msg.text)
            self.assertIn("说明：AA", tx_msg.text)

            # Transfer status updates to accepted -> edits existing Telegram message in place
            self.daemon.messages["tx_bob"]["summary"] = {
                "kind": "transfer", "status": "accepted", "amountText": "￥50.00",
                "memo": "AA", "isGroup": True, "recipientId": "wxid_bob",
            }
            await self.b.handle_event({
                "cursor": "3", "kind": "message.updated",
                "data": {"messageId": "tx_bob", "threadId": room, "origin": "live", "direction": "incoming"},
            })
            self.assertIn("💸 <b>微信转账 · ￥50.00</b>（已收款）", tx_msg.text)
            self.assertIn("收款人：Bob群昵称", tx_msg.text)

        # 3) Quote with embeddedSummary renders localized Chinese instead of English embeddedText
        self.daemon.add_message(
            "q_unmapped", room, "我收一下",
            type_=49, appMessageType=57, sender="wxid_bob", server="9503",
            quote={
                "senderName": "Alice",
                "messageId": "unknown_old_msg",
                "embeddedText": "[Transfer]\n￥66.00 · Pending",
                "embeddedSummary": {
                    "kind": "transfer", "status": "pending", "amountText": "￥66.00", "isGroup": True,
                },
            },
        )
        await self.b.handle_event({
            "cursor": "4", "kind": "message.committed",
            "data": {"messageId": "q_unmapped", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        quoted_msg = self.b.bot.sent[-1]
        self.assertIn("<blockquote>Alice：[转账] ￥66.00 · 待收款</blockquote>", quoted_msg.text)
        self.assertNotIn("[Transfer]", quoted_msg.text)

        # Looked-up orig message with `summary` also formats in Chinese via quote_msg_summary
        self.assertEqual(
            self.b._quote_msg_summary({
                "type": 66,
                "body": "[Shared contact]\n张三",
                "summary": {
                    "kind": "contact_card", "cardKind": "wecom", "nickname": "张三", "organization": "腾讯",
                },
            }),
            "[企业微信名片] 张三 (腾讯)",
        )


class MediaRetryV341Tests(unittest.IsolatedAsyncioTestCase):
    """Tests for agent-wechat 3.4.1 retryable media asset renewal and non-retryable failed fast-path."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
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
        self.b.wx._read_retry_delays = (0.0, 0.0)
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.owner_id = 999
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_v341_transient_sticker_and_image_failures_retry_once_when_asset_retryable(self):
        from tests.fakes import _png

        png = _png(160, 160, (20, 180, 90))
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("st_flaky", "wxid_bob", None, type_=47)
        self.daemon.media["st_flaky"] = [{
            "id": "ast_flaky", "kind": "sticker", "variant": "original", "state": "pending",
            "retryable": True, "advertisedByteLength": len(png),
        }]
        self.daemon.media_bytes["ast_flaky"] = (png, "image/png")

        self.daemon.add_message("img_flaky", "wxid_bob", None, type_=3)
        self.daemon.media["img_flaky"] = [
            {
                "id": "aimg_orig", "kind": "image", "variant": "original", "state": "pending",
                "retryable": True, "advertisedByteLength": len(png),
            },
            {
                "id": "aimg_thumb", "kind": "image", "variant": "thumbnail", "state": "available",
                "actualVariant": "thumbnail", "retryable": False, "byteLength": 4, "contentType": "image/png",
            },
        ]
        self.daemon.media_bytes["aimg_orig"] = (png, "image/png")

        attempts: dict[str, int] = {"st_flaky": 0, "img_flaky": 0}
        orig_handler = self.daemon.handler

        def flaky_v341(request: httpx.Request) -> httpx.Response:
            for mid, aid in (("st_flaky", "ast_flaky"), ("img_flaky", "aimg_orig")):
                if request.method == "POST" and request.url.path.endswith(f"/messages/{mid}/media-transfers"):
                    attempts[mid] += 1
                    if attempts[mid] == 1:
                        self.daemon.media_transfers.append((mid, json.loads(request.content)))
                        jid = f"flaky-{mid}-1"
                        self.daemon.transfer_jobs[jid] = {
                            "id": jid, "state": "failed", "reason": "cdn_download_failed", "retryable": False,
                        }
                        for a in self.daemon.media[mid]:
                            if a["id"] == aid:
                                a["state"] = "failed"
                                a["reason"] = "cdn_download_failed"
                                a["retryable"] = True
                        return httpx.Response(202, json={"id": jid, "state": "queued"})
                    for a in self.daemon.media[mid]:
                        if a["id"] == aid:
                            a.update(state="available", actualVariant="original", contentType="image/png",
                                     byteLength=len(png), reason=None, retryable=False)
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(flaky_v341),
            headers={"Authorization": "Bearer secret-token"},
        )

        # Sticker renews once on transient cdn_download_failed and downloads cleanly
        st_res = await self.b.wx.download_media(self.daemon.messages["st_flaky"], 10 * 1024 * 1024)
        self.assertNotIsInstance(st_res, str)
        self.assertEqual(attempts["st_flaky"], 2)

        # Image renews `original` once and keeps full resolution instead of degrading to `thumbnail`
        img_res = await self.b.wx.download_media(self.daemon.messages["img_flaky"], 10 * 1024 * 1024)
        self.assertNotIsInstance(img_res, str)
        self.assertEqual(attempts["img_flaky"], 2)
        self.assertEqual(img_res.size, len(png))

    async def test_non_transient_or_non_retryable_failures_do_not_retry(self):
        self.daemon.add_thread("wxid_bob", "Bob")

        # 1) Permanent failure reason (media_integrity_failed) is NOT retried even when asset.retryable is True
        self.daemon.add_message("st_bad_md5", "wxid_bob", None, type_=47)
        self.daemon.media["st_bad_md5"] = [{
            "id": "ast_md5", "kind": "sticker", "variant": "original", "state": "pending", "retryable": True,
        }]
        # 2) Older hub (< 3.4.1) sets asset.retryable = False on cdn_download_failed -> NOT retried
        self.daemon.add_message("st_old_hub", "wxid_bob", None, type_=47)
        self.daemon.media["st_old_hub"] = [{
            "id": "ast_old", "kind": "sticker", "variant": "original", "state": "pending", "retryable": False,
        }]
        # 3) Already-failed non-retryable asset skips POST /media-transfers altogether
        self.daemon.add_message("vid_dead", "wxid_bob", None, type_=43)
        self.daemon.media["vid_dead"] = [{
            "id": "avid_dead", "kind": "video", "variant": "normal", "state": "failed",
            "retryable": False, "reason": "media_integrity_failed",
        }]

        calls: dict[str, int] = {"st_bad_md5": 0, "st_old_hub": 0, "vid_dead": 0}
        orig_handler = self.daemon.handler

        def strict_handler(request: httpx.Request) -> httpx.Response:
            for mid, reason, retryable in (
                ("st_bad_md5", "media_integrity_failed", True),
                ("st_old_hub", "cdn_download_failed", False),
                ("vid_dead", "media_integrity_failed", False),
            ):
                if request.method == "POST" and request.url.path.endswith(f"/messages/{mid}/media-transfers"):
                    calls[mid] += 1
                    jid = f"strict-{mid}-{calls[mid]}"
                    self.daemon.transfer_jobs[jid] = {
                        "id": jid, "state": "failed", "reason": reason, "retryable": False,
                    }
                    self.daemon.media[mid][0].update(state="failed", reason=reason, retryable=retryable)
                    return httpx.Response(202, json={"id": jid, "state": "queued"})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(strict_handler),
            headers={"Authorization": "Bearer secret-token"},
        )

        self.assertEqual(
            await self.b.wx.download_media(self.daemon.messages["st_bad_md5"], 10 * 1024 * 1024),
            "media_integrity_failed",
        )
        self.assertEqual(calls["st_bad_md5"], 1)

        self.assertEqual(
            await self.b.wx.download_media(self.daemon.messages["st_old_hub"], 10 * 1024 * 1024),
            "cdn_download_failed",
        )
        self.assertEqual(calls["st_old_hub"], 1)

        self.assertEqual(
            await self.b.wx.download_media(self.daemon.messages["vid_dead"], 10 * 1024 * 1024),
            "media_integrity_failed",
        )
        self.assertEqual(calls["vid_dead"], 0)


class PaymentExpiryV370Tests(unittest.IsolatedAsyncioTestCase):
    """Tests for agent-wechat 3.7.0 payment expiry notices, pending-group buffer updates, and red-packet quotes."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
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

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_payment_expiry_system_notices_and_in_place_updates(self):
        self.daemon.add_thread("wxid_bob", "Bob")

        # 1) Outgoing transfer starts pending, then settles to expired via message.updated (plain-text fallback)
        with mock.patch("bridge.cards.render_transfer_card", return_value=None):
            self.daemon.add_message(
                "tx_out_1", "wxid_bob", "[Transfer]\n￥0.01 · Pending",
                type_=49, appMessageType=2000, direction="outgoing", sender="wxid_me", server="11",
                summary={"kind": "transfer", "status": "pending", "amountText": "￥0.01", "isGroup": False},
            )
            await self.b.handle_event({
                "cursor": "1", "kind": "message.committed",
                "data": {"messageId": "tx_out_1", "threadId": "wxid_bob", "origin": "live", "direction": "outgoing"},
            })
            tx_tg = self.b.bot.sent[-1]
            self.assertEqual(tx_tg.text, "<b>我</b>（手机端）：\n💸 <b>微信转账 · ￥0.01</b>（待对方收款）")

            # 2) Receiver's type-45 reminder shares one messageId across reminders -> expiry notice
            self.daemon.add_message(
                "pay_rem_12", "wxid_bob", "你有一笔待接收的转账",
                type_=10000, direction="incoming", sender=None, server="12",
            )
            await self.b.handle_event({
                "cursor": "2", "kind": "message.committed",
                "data": {"messageId": "pay_rem_12", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
            })
            rem_tg = self.b.bot.sent[-1]
            self.assertEqual(rem_tg.text, "<i>你有一笔待接收的转账</i>")

            self.daemon.messages["pay_rem_12"]["body"] = "你的转账将于2小时后过期"
            await self.b.handle_event({
                "cursor": "3", "kind": "message.updated",
                "data": {"messageId": "pay_rem_12", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
            })
            self.assertEqual(rem_tg.text, "<i>你的转账将于2小时后过期</i>")

            self.daemon.messages["pay_rem_12"]["body"] = "转账已过期"
            self.daemon.messages["tx_out_1"]["body"] = "[Transfer]\n￥0.01 · Expired"
            self.daemon.messages["tx_out_1"]["summary"]["status"] = "expired"
            await self.b.handle_event({
                "cursor": "4", "kind": "message.updated",
                "data": {"messageId": "pay_rem_12", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
            })
            await self.b.handle_event({
                "cursor": "5", "kind": "message.updated",
                "data": {"messageId": "tx_out_1", "threadId": "wxid_bob", "origin": "live", "direction": "outgoing"},
            })
            self.assertEqual(rem_tg.text, "<i>转账已过期</i>")
            self.assertEqual(tx_tg.text, "<b>我</b>（手机端）：\n💸 <b>微信转账 · ￥0.01</b>（已过期）")

        # 3) Payer's type-10000 payment system notice with direction="outgoing" must NOT get "我（手机端）："
        #    header and must NOT stall on pending_sends.
        self.b.pending_sends["wxid_bob"] = 1
        try:
            self.daemon.add_message(
                "pay_exp_13", "wxid_bob", "转账过期未收款，已退还",
                type_=10000, direction="outgoing", sender=None, server="13",
            )
            await self.b.handle_event({
                "cursor": "6", "kind": "message.committed",
                "data": {"messageId": "pay_exp_13", "threadId": "wxid_bob", "origin": "live", "direction": "outgoing"},
            })
            exp_tg = self.b.bot.sent[-1]
            self.assertEqual(exp_tg.text, "<i>转账过期未收款，已退还</i>")

            self.daemon.messages["pay_exp_13"]["body"] = "转账过期未收款，已退回零钱"
            await self.b.handle_event({
                "cursor": "7", "kind": "message.updated",
                "data": {"messageId": "pay_exp_13", "threadId": "wxid_bob", "origin": "live", "direction": "outgoing"},
            })
            self.assertEqual(exp_tg.text, "<i>转账过期未收款，已退回零钱</i>")
        finally:
            self.b.pending_sends.pop("wxid_bob", None)

    async def test_pending_group_buffer_refreshes_on_message_updated_before_bind(self):
        self.b.bot_only = True
        self.b.topics = False
        self.daemon.add_thread("wxid_new", "Charlie")

        self.daemon.add_message(
            "tx_buf", "wxid_new", "[Transfer]\n￥88.00 · Pending",
            type_=49, appMessageType=2000, direction="incoming", sender="wxid_new", server="201",
            summary={"kind": "transfer", "status": "pending", "amountText": "￥88.00", "isGroup": False},
        )
        self.daemon.add_message(
            "rem_buf", "wxid_new", "你有一笔待接收的转账",
            type_=10000, direction="incoming", sender=None, server="202",
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "tx_buf", "threadId": "wxid_new", "origin": "live", "direction": "incoming"},
        })
        await self.b.handle_event({
            "cursor": "2", "kind": "message.committed",
            "data": {"messageId": "rem_buf", "threadId": "wxid_new", "origin": "live", "direction": "incoming"},
        })
        priv_cards = [m for m in self.b.bot.sent if m.chat == 999]
        self.assertEqual(len(priv_cards), 1)
        self.assertIn("待收款", priv_cards[0].text)
        self.assertIn("你有一笔待接收的转账", priv_cards[0].text)

        # Transfer expires before the user binds a Telegram group -> updates buffered messages & card in place
        self.daemon.messages["tx_buf"]["summary"]["status"] = "expired"
        self.daemon.messages["tx_buf"]["body"] = "[Transfer]\n￥88.00 · Expired"
        self.daemon.messages["rem_buf"]["body"] = "转账已过期"
        await self.b.handle_event({
            "cursor": "3", "kind": "message.updated",
            "data": {"messageId": "tx_buf", "threadId": "wxid_new", "origin": "live", "direction": "incoming"},
        })
        await self.b.handle_event({
            "cursor": "4", "kind": "message.updated",
            "data": {"messageId": "rem_buf", "threadId": "wxid_new", "origin": "live", "direction": "incoming"},
        })
        priv_cards_after = [m for m in self.b.bot.sent if m.chat == 999]
        self.assertEqual(len(priv_cards_after), 1)
        self.assertIn("已过期", priv_cards[0].text)
        self.assertIn("转账已过期", priv_cards[0].text)
        self.assertNotIn("待收款", priv_cards[0].text)

        # Binding the group flushes the updated messages rather than stale pending ones (plain-text fallback)
        with mock.patch("bridge.cards.render_transfer_card", return_value=None):
            _, flushed = await self.b._finish_bot_group_bind("wxid_new", -5001, init_chat=False)
        self.assertEqual(flushed, 2)
        group_msgs = [m.text for m in self.b.bot.sent if m.chat == -5001]
        self.assertEqual(group_msgs, [
            "💸 <b>微信转账 · ￥88.00</b>（已过期）",
            "<i>转账已过期</i>",
        ])

    def test_red_packet_summary_quote_includes_status(self):
        from bridge.formatting import quote_inline_text, quote_msg_summary

        self.assertEqual(
            quote_inline_text({
                "embeddedSummary": {
                    "kind": "red_packet", "scene": "ordinary", "status": "expired", "greeting": "恭喜发财",
                },
            }),
            "[红包] 恭喜发财 · 已过期",
        )
        self.assertEqual(
            quote_msg_summary({
                "type": 49, "appMessageType": 2001,
                "summary": {
                    "kind": "red_packet", "scene": "ordinary", "status": "opened",
                    "greeting": "大吉大利", "recipientId": "wxid_me",
                },
            }),
            "[专属红包] 大吉大利 · 已领取",
        )
        self.assertEqual(
            quote_msg_summary({
                "type": 49, "appMessageType": 2001,
                "summary": {
                    "kind": "red_packet", "scene": "ordinary", "status": "unknown", "greeting": "新年快乐",
                },
            }),
            "[红包] 新年快乐",
        )

    def test_v39_contact_card_summary_region_self_remark_and_error_codes(self):
        from bridge.formatting import MEDIA_REASONS, format_wx_body, quote_inline_text, quote_msg_summary

        self_card = format_wx_body({
            "type": 42,
            "body": "[Shared contact]\nNick",
            "summary": {
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Nick",
                "alias": "nick_id",
                "region": "Hangzhou, Zhejiang",
                "contactId": "wxid_self",
                "isSelf": True,
                "avatarAvailable": True,
            },
        }, resolve_name=lambda uid: "我")
        self.assertIn("🪪 <b>个人名片</b> · 本人", self_card)
        self.assertIn("地区：浙江 杭州", self_card)
        self.assertIn("微信号：<code>nick_id</code>", self_card)
        self.assertNotIn("备注：", self_card)

        friend_card = format_wx_body({
            "type": 42,
            "body": "[Shared contact]\nDan Nick",
            "summary": {
                "kind": "contact_card",
                "cardKind": "personal",
                "nickname": "Dan Nick",
                "region": "上海",
                "contactId": "wxid_dan",
            },
        }, resolve_name=lambda uid: "阿丹" if uid == "wxid_dan" else "")
        self.assertIn("<b>Dan Nick</b>", friend_card)
        self.assertIn("备注：阿丹", friend_card)
        self.assertIn("地区：上海", friend_card)

        self.assertEqual(
            quote_inline_text({
                "embeddedSummary": {
                    "kind": "contact_card", "cardKind": "personal", "nickname": "Nick", "isSelf": True,
                },
            }),
            "[个人名片·本人] Nick",
        )
        self.assertEqual(
            quote_msg_summary({
                "type": 42,
                "summary": {"kind": "contact_card", "cardKind": "personal", "nickname": "Nick", "isSelf": True},
            }),
            "[个人名片·本人] Nick",
        )
        for code in (
            "invalid_contact_card_request",
            "unsupported_contact_card_target",
            "contact_not_found",
            "contact_card_avatar_unavailable",
            "unsupported_application_media",
        ):
            self.assertIn(code, MEDIA_REASONS)
            self.assertNotEqual(MEDIA_REASONS[code], code)

    def test_v400_pat_channels_card_group_note_and_shared_sticker_formatting(self):
        from bridge.formatting import (
            APP_TYPE_NAMES,
            contact_card_caption_tail,
            format_wx_body,
            quote_inline_text,
            quote_msg_summary,
        )

        # Channels contact card (49/50)
        ch_summary = {
            "kind": "contact_card",
            "cardKind": "channels",
            "nickname": "示例视频号",
            "username": "v2_demo@finder",
            "certInfo": "科技博主",
            "verified": True,
        }
        ch_html = format_wx_body({"type": 49, "appMessageType": 50, "summary": ch_summary})
        self.assertIn("🎬 <b>视频号名片</b> · 已认证", ch_html)
        self.assertIn("<b>示例视频号</b>", ch_html)
        self.assertIn("认证：科技博主", ch_html)
        self.assertNotIn("@finder", ch_html)
        self.assertEqual(contact_card_caption_tail(ch_summary), "")
        self.assertEqual(quote_inline_text({"embeddedSummary": ch_summary}), "[视频号名片] 示例视频号")
        self.assertEqual(quote_msg_summary({"type": 49, "appMessageType": 50, "summary": ch_summary}), "[视频号名片] 示例视频号")

        # Group Note (49/53)
        gn_summary = {
            "kind": "group_note",
            "noteId": "note-1",
            "title": "团建接龙",
            "format": "例：姓名",
            "extra": "截止明晚",
            "entries": [{"text": "Alice"}, {"text": "Bob"}],
        }
        gn_html = format_wx_body({"type": 49, "appMessageType": 53, "summary": gn_summary})
        self.assertIn("📋 <b>群接龙</b>（共 2 条）", gn_html)
        self.assertIn("<b>团建接龙</b>", gn_html)
        self.assertIn("<i>例：姓名</i>", gn_html)
        self.assertIn("1. Alice\n2. Bob", gn_html)
        self.assertIn("截止明晚", gn_html)
        self.assertEqual(quote_inline_text({"embeddedSummary": gn_summary}), "[群接龙] 团建接龙")
        self.assertEqual(quote_msg_summary({"type": 49, "appMessageType": 53, "summary": gn_summary}), "[群接龙] 团建接龙")
        self.assertEqual(quote_inline_text({"type": 49, "appMessageType": 53}), "[群接龙]")

        # Pat (49/62)
        pat_summary = {"kind": "pat", "fromId": "wxid_alice", "pattedId": "wxid_bob", "targetsSelf": False, "suffix": "的头"}
        self.assertEqual(
            format_wx_body({"type": 49, "appMessageType": 62, "body": "Alice 拍了拍 Bob 的头", "summary": pat_summary}),
            "<i>Alice 拍了拍 Bob 的头</i>",
        )
        self.assertEqual(
            format_wx_body(
                {"type": 49, "appMessageType": 62, "body": "", "summary": pat_summary},
                resolve_name=lambda uid: {"wxid_alice": "爱丽丝", "wxid_bob": "鲍勃"}.get(uid, ""),
            ),
            "<i>爱丽丝 拍了拍 鲍勃的头</i>",
        )
        self.assertEqual(
            quote_inline_text({"embeddedText": "Alice 拍了拍 Bob", "embeddedSummary": pat_summary}),
            "[拍一拍] Alice 拍了拍 Bob",
        )
        self.assertEqual(
            quote_msg_summary({"type": 49, "appMessageType": 62, "body": "Alice 拍了拍 Bob", "summary": pat_summary}),
            "[拍一拍] Alice 拍了拍 Bob",
        )

        # Shared sticker (49/8) and new APP_TYPE_NAMES
        self.assertEqual(format_wx_body({"type": 49, "appMessageType": 8}), "[表情]")
        self.assertEqual(quote_msg_summary({"type": 49, "appMessageType": 8}), "[表情]")
        self.assertEqual(quote_inline_text({"type": 49, "appMessageType": 8}), "[表情]")
        for sub, label in ((8, "表情"), (50, "视频号名片"), (53, "群接龙"), (62, "拍一拍"), (2002, "亲属卡"), (2011, "转账")):
            self.assertEqual(APP_TYPE_NAMES[sub], label)

        # v4.0.0 fine-grained HTTP & feature error translations across media/contacts/groups
        from bridge.contacts import CONTACT_ERRORS, friendly
        from bridge.formatting import MEDIA_REASONS
        from bridge.groups import GROUP_ERRORS, group_error

        for code in (
            "file_upload_pending",
            "chat_history_item_required",
            "chat_history_item_not_found",
            "unsupported_application_media",
            "service_stopping",
            "session_superseded",
            "push_session_superseded",
            "authorization_generation_changed",
            "completed_upload_retry_not_admitted",
            "media_disconnected",
            "media_server_id_missing",
            "media_voice_length_missing",
            "read_notification_boundary_unavailable",
            "profile_format_key_required",
            "invalid_pat_request",
            "pat_reference_unavailable",
        ):
            self.assertIn(code, MEDIA_REASONS)
            self.assertNotEqual(MEDIA_REASONS[code], code)
        for code in (
            "service_stopping",
            "session_superseded",
            "push_session_superseded",
            "authorization_generation_changed",
        ):
            self.assertIn(code, CONTACT_ERRORS)
            self.assertIn(code, GROUP_ERRORS)
            self.assertNotEqual(friendly(code), code)
            self.assertNotEqual(group_error(code), code)

    def test_v410_error_code_translations(self):
        from bridge.contacts import CONTACT_ERRORS, friendly
        from bridge.formatting import MEDIA_REASONS
        from bridge.groups import GROUP_ERRORS, group_error

        for code in (
            "wxgf_unsupported",
            "wxgf_key_picture_missing",
            "media_metadata_invalid",
            "group_qr_code_unavailable",
            "contact_label_id_invalid",
            "contact_label_id_repeated",
            "contact_label_name_empty",
            "contact_label_name_invalid_character",
            "contact_label_name_taken",
            "contact_label_name_too_long",
            "contact_label_not_found",
            "transfer_status_unavailable",
            "transfer_target_unavailable",
            "real_name_required",
            "favorite_not_found",
            "favorite_tag_not_found",
            "invalid_favorite_tag",
            "invalid_favorite_type",
            "favorite_change_rejected",
            "favorite_change_uncertain",
            "invalid_moments_request",
            "moment_not_found",
            "moment_media_unavailable",
            "moments_media_download_failed",
            "moments_media_integrity_failed",
            "moments_media_key_missing",
            "moments_media_source_invalid",
            "moments_media_source_not_allowed",
            "moments_media_too_large",
            "moments_rejected",
            "moments_reply_invalid",
            "moments_request_failed",
        ):
            self.assertIn(code, MEDIA_REASONS)
            self.assertNotEqual(MEDIA_REASONS[code], code)

        for code in (
            "contact_label_id_invalid",
            "contact_label_id_repeated",
            "contact_label_name_empty",
            "contact_label_name_invalid_character",
            "contact_label_name_taken",
            "contact_label_name_too_long",
            "contact_label_not_found",
        ):
            self.assertIn(code, CONTACT_ERRORS)
            self.assertNotEqual(friendly(code), code)
            self.assertNotEqual(group_error(code), code)

        self.assertIn("group_qr_code_unavailable", GROUP_ERRORS)
        self.assertNotEqual(group_error("group_qr_code_unavailable"), "group_qr_code_unavailable")

    def test_v415_error_code_translations(self):
        from bridge.contacts import CONTACT_ERRORS
        from bridge.formatting import MEDIA_REASONS
        from bridge.groups import GROUP_ERRORS

        for code in (
            "recall_window_expired",
            "not_eligible",
            "idempotency_key_expired",
            "article_blocked",
            "voice_audio_unavailable",
            "voice_message_required",
            "voice_transcription_failed",
            "voice_transcription_timeout",
            "message_not_found",
            "invalid_location_request",
            "contact_remark_image_not_set",
            "contact_remark_image_unavailable",
            "contact_remark_image_update_failed",
            "invalid_contact_remark_image",
            "group_change_rejected",
            "group_change_uncertain",
            "group_member_not_found",
            "group_pin_id_invalid",
            "group_pin_limit_reached",
            "group_pin_not_found",
            "group_pin_rejected",
            "group_pin_uncertain",
            "group_pin_unsupported_message",
            "group_pins_unavailable",
        ):
            self.assertIn(code, MEDIA_REASONS)
            self.assertNotEqual(MEDIA_REASONS[code], code)

        for code in (
            "contact_remark_image_not_set",
            "contact_remark_image_unavailable",
            "contact_remark_image_update_failed",
            "invalid_contact_remark_image",
        ):
            self.assertIn(code, CONTACT_ERRORS)

        for code in (
            "group_change_rejected",
            "group_change_uncertain",
            "group_member_not_found",
            "group_pin_id_invalid",
            "group_pin_limit_reached",
            "group_pin_not_found",
            "group_pin_rejected",
            "group_pin_uncertain",
            "group_pin_unsupported_message",
            "group_pins_unavailable",
        ):
            self.assertIn(code, GROUP_ERRORS)







