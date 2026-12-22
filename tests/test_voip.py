"""Tests for Native Telegram P2P VoIP bridge: config, audio mixer, FFmpeg video pipes, /voip login, and P2P calls."""
from __future__ import annotations

import array
import asyncio
from dataclasses import dataclass
from enum import IntEnum
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path

import httpx
from telethon import errors, types

from bridge import _slim_telethon
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from bridge.stickers import find_ffmpeg
from bridge.wechat import WXCM_KIND_H264, WXCM_KIND_JPEG
from bridge.voip_media import (
    AnnexBSplitter,
    ConferenceAudioMixer,
    FFmpegVideoDecoder,
    FFmpegVideoEncoder,
    PcmFrameSlicer,
    RingbackToneGenerator,
    UplinkBacklogTrimmer,
    ffmpeg_supports_libx264,
    pcm_peak,
    rotation_to_wxcm_flag,
    wxcm_flag_to_rotation,
)
from tests.fakes import FakeBot, FakeDaemon, FakeUser, _CallbackEvent


class VoipConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = BridgeConfig()
        self.assertTrue(cfg.voip_calls)
        self.assertEqual(cfg.voip_video_codec, "h264")
        self.assertTrue(cfg.voip_dynamic_name)

    def test_toml_and_env_overrides_and_codec_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                '[wechat]\ntoken = "wx-secret"\n'
                '[telegram]\nbot_token = "123:abc"\n'
                '[bridge]\nvoip_calls = false\nvoip_video_codec = "MJPEG"\nvoip_dynamic_name = false\n',
                encoding="utf-8",
            )
            loaded = load_config(toml_path, environ={})
            self.assertFalse(loaded.bridge.voip_calls)
            self.assertEqual(loaded.bridge.voip_video_codec, "jpeg")
            self.assertFalse(loaded.bridge.voip_dynamic_name)

            overridden = load_config(
                toml_path,
                environ={
                    "VOIP_CALLS": "true",
                    "VOIP_VIDEO_CODEC": "OFF",
                    "VOIP_DYNAMIC_NAME": "1",
                },
            )
            self.assertTrue(overridden.bridge.voip_calls)
            self.assertEqual(overridden.bridge.voip_video_codec, "off")
            self.assertTrue(overridden.bridge.voip_dynamic_name)

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            BridgeConfig(voip_calls="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BridgeConfig(voip_dynamic_name=1)  # type: ignore[arg-type]
        for bad_codec in ("vp9", "hevc", "", "true"):
            with self.assertRaises(ValueError, msg=f"codec {bad_codec!r} should fail"):
                BridgeConfig(voip_video_codec=bad_codec)
        with self.assertRaises(ValueError):
            BridgeConfig(voip_video_codec=True)  # type: ignore[arg-type]


def _make_i420_quadrant_frame(width: int, height: int, *, top_left_y: int = 220, other_y: int = 40) -> bytes:
    """Create a real I420 frame whose top-left quadrant is bright and the remaining 3 quadrants are dark."""
    y_plane = bytearray(width * height)
    half_w, half_h = width // 2, height // 2
    for r in range(height):
        row_off = r * width
        for c in range(width):
            y_plane[row_off + c] = top_left_y if (r < half_h and c < half_w) else other_y
    uv_size = (width // 2) * (height // 2)
    return bytes(y_plane) + (b"\x80" * (uv_size * 2))


class VoipMediaTests(unittest.IsolatedAsyncioTestCase):
    def test_pcm_frame_slicer_handles_split_and_merged_chunks(self):
        slicer = PcmFrameSlicer(frame_bytes=640)
        self.assertEqual(slicer.push(b"\x01\x00" * 160), [])  # 320B < 640B
        out = slicer.push(b"\x02\x00" * 500)  # +1000B -> 1320B -> 2 frames (1280B) + 40B remainder
        self.assertEqual(len(out), 2)
        self.assertEqual(len(out[0]), 640)
        self.assertEqual(len(out[1]), 640)
        self.assertEqual(out[0][:4], b"\x01\x00\x01\x00")
        self.assertEqual(out[1][:4], b"\x02\x00\x02\x00")

    def test_uplink_backlog_trimmer_soft_and_hard_watermarks(self):
        trimmer = UplinkBacklogTrimmer(sample_rate=16000, soft_ms=120.0, hard_ms=300.0, quiet_peak=400)
        quiet_20ms = array.array("h", [100] * 320).tobytes()
        loud_20ms = array.array("h", [6000] * 320).tobytes()
        self.assertEqual(pcm_peak(quiet_20ms), 100)
        self.assertEqual(pcm_peak(loud_20ms), 6000)

        # Push 6 chunks (120ms) at t=10.0 -> all accepted
        for _ in range(6):
            self.assertFalse(trimmer.should_drop(320, 6000, now=10.0))
        # At 140ms (>120ms soft), quiet chunk is dropped, but loud chunk is kept
        self.assertTrue(trimmer.should_drop(320, 100, now=10.0))
        self.assertFalse(trimmer.should_drop(320, 6000, now=10.0))
        # Fill up to >300ms (15 chunks total = 300ms) -> even loud chunk is dropped above hard limit
        for _ in range(8):
            trimmer.should_drop(320, 6000, now=10.0)
        self.assertTrue(trimmer.should_drop(320, 6000, now=10.0))
        # After 0.35s wall-clock drain, backlog clears and chunks flow again
        self.assertFalse(trimmer.should_drop(320, 100, now=10.35))

    def test_conference_audio_mixer_sums_tracks_and_soft_clips(self):
        mixer = ConferenceAudioMixer(sample_rate=16000, frame_samples=320, start_buffer_ms=40.0)
        # Silence when no track has reached 40ms start buffer
        t1_chunk = array.array("h", [12000] * 320).tobytes()
        t2_chunk = array.array("h", [15000] * 320).tobytes()
        mixer.push_track(1, t1_chunk, now=1.0)
        self.assertEqual(mixer.mix_frame(now=1.0), b"\x00" * 640)

        # Push second 20ms frame (total 40ms >= start_buffer_ms) for two loud tracks (12000 + 15000 = 27000 > 16384)
        mixer.push_track(1, t1_chunk, now=1.02)
        mixer.push_track(2, t2_chunk + t2_chunk, now=1.02)
        mixed = mixer.mix_frame(now=1.02)
        self.assertEqual(len(mixed), 640)
        samples = array.array("h")
        samples.frombytes(mixed)
        # Linear sum would be 27000, soft clip bends above 16384 while staying strictly < 27000 and <= 32767
        self.assertGreater(samples[10], 16384)
        self.assertLess(samples[10], 27000)

        # Removing track 2 leaves only track 1 (12000 <= 16384 -> exact linear 12000)
        mixer.remove_track(2)
        mixed_single = mixer.mix_frame(now=1.04)
        single_samples = array.array("h")
        single_samples.frombytes(mixed_single)
        self.assertEqual(single_samples[10], 12000)

    def test_ringback_tone_cadence_and_smooth_envelope(self):
        gen = RingbackToneGenerator(sample_rate=16000, frame_samples=320, on_seconds=1.0, off_seconds=3.0)
        first = array.array("h")
        first.frombytes(gen.next_frame())
        self.assertEqual(len(first), 320)
        # Fade-in starts at 0 (no click) and rises smoothly
        self.assertEqual(first[0], 0)
        mid_frames = [gen.next_frame() for _ in range(49)]  # finish the 1.0s (50 frames) active burst
        self.assertGreater(pcm_peak(mid_frames[20]), 2000)
        # Frame 51 enters the 3.0s silent off window
        silent = gen.next_frame()
        self.assertEqual(silent, b"\x00" * 640)

    def test_annexb_splitter_and_rotation_flags(self):
        self.assertEqual(rotation_to_wxcm_flag(0), 0x00)
        self.assertEqual(rotation_to_wxcm_flag(90), 0x04)
        self.assertEqual(rotation_to_wxcm_flag(180), 0x08)
        self.assertEqual(rotation_to_wxcm_flag(270), 0x0C)
        self.assertEqual(wxcm_flag_to_rotation(0x05), 90)
        self.assertEqual(wxcm_flag_to_rotation(0x0C), 270)

        splitter = AnnexBSplitter()
        # AU 1: AUD(9) + SPS(7) + PPS(8) + IDR(5, first_mb=0 -> 0x88)
        au1 = b"\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x00\x01\x68\xce\x3c\x80\x00\x00\x00\x01\x65\x88\x84\x21"
        # AU 2: AUD(9) + non-IDR P-slice(1, first_mb=0 -> 0x9a)
        au2 = b"\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x41\x9a\x22\x11"
        # Feed split mid-stream + second AU + flush
        out1 = splitter.feed(au1[:12])
        self.assertEqual(out1, [])
        out2 = splitter.feed(au1[12:] + au2)
        self.assertEqual(len(out2), 1)
        payload1, is_kf1 = out2[0]
        self.assertTrue(is_kf1)
        self.assertEqual(payload1, au1)
        flushed = splitter.flush()
        self.assertEqual(len(flushed), 1)
        payload2, is_kf2 = flushed[0]
        self.assertFalse(is_kf2)
        self.assertEqual(payload2, au2)

    async def test_ffmpeg_h264_and_mjpeg_roundtrip_and_backpressure_keyframe_request(self):
        ffmpeg = find_ffmpeg()
        self.assertIsNotNone(ffmpeg, "ffmpeg binary must be available via system PATH or imageio-ffmpeg")
        has_x264 = ffmpeg_supports_libx264(ffmpeg)

        # 1) MJPEG round-trip with 90-degree clockwise rotation transposed upright
        jpeg_packets: list[tuple[int, int, bytes]] = []

        async def on_jpeg_pkt(kind: int, flags: int, payload: bytes) -> None:
            jpeg_packets.append((kind, flags, payload))

        enc_jpg = FFmpegVideoEncoder(
            codec="jpeg", max_width=640, max_height=480, max_fps=15, on_packet=on_jpeg_pkt, ffmpeg_path=ffmpeg,
        )
        decoded_jpg: list[tuple[bytes, int, int, int]] = []

        async def on_dec_jpg(i420: bytes, w: int, h: int, rot: int) -> None:
            decoded_jpg.append((i420, w, h, rot))

        dec_jpg = FFmpegVideoDecoder(
            out_width=160, out_height=120, on_frame=on_dec_jpg, ffmpeg_path=ffmpeg,
        )
        try:
            src_frame = _make_i420_quadrant_frame(160, 120, top_left_y=220, other_y=40)
            for _ in range(3):
                await enc_jpg.push_i420(src_frame, 160, 120, rotation_deg=90)
                await asyncio.sleep(0.04)
            for _ in range(40):
                if jpeg_packets:
                    break
                await asyncio.sleep(0.05)
            self.assertGreaterEqual(len(jpeg_packets), 1)
            kind, flags, jpg_bytes = jpeg_packets[0]
            self.assertEqual(kind, WXCM_KIND_JPEG)
            self.assertEqual(flags, 0)  # JPEG TX is upright with flags == 0
            self.assertTrue(jpg_bytes.startswith(b"\xff\xd8") and jpg_bytes.endswith(b"\xff\xd9"))

            await dec_jpg.push_packet(kind, flags, jpg_bytes)
            for _ in range(40):
                if decoded_jpg:
                    break
                await asyncio.sleep(0.05)
            self.assertGreaterEqual(len(decoded_jpg), 1)
            raw_out, dw, dh, drot = decoded_jpg[0]
            self.assertEqual((dw, dh, drot), (160, 120, 0))
            self.assertEqual(len(raw_out), 160 * 120 * 3 // 2)
        finally:
            await enc_jpg.close()
            await dec_jpg.close()

        # 2) H.264 Annex-B round-trip preserving FLAG_ROTATE_90 (0x04) & decoder keyframe recovery
        if has_x264:
            h264_packets: list[tuple[int, int, bytes]] = []

            async def on_h264_pkt(kind: int, flags: int, payload: bytes) -> None:
                h264_packets.append((kind, flags, payload))

            enc_h264 = FFmpegVideoEncoder(
                codec="h264", max_width=640, max_height=480, max_fps=15, on_packet=on_h264_pkt, ffmpeg_path=ffmpeg,
            )
            kf_requests: list[float] = []

            async def on_kf_needed() -> None:
                kf_requests.append(asyncio.get_running_loop().time())

            decoded_h264: list[tuple[bytes, int, int, int]] = []

            async def on_dec_h264(i420: bytes, w: int, h: int, rot: int) -> None:
                decoded_h264.append((i420, w, h, rot))

            dec_h264 = FFmpegVideoDecoder(
                out_width=160, out_height=120, on_frame=on_dec_h264,
                on_keyframe_needed=on_kf_needed, keyframe_cooldown=0.05, ffmpeg_path=ffmpeg,
            )
            try:
                src_frame = _make_i420_quadrant_frame(160, 120)
                for _ in range(4):
                    await enc_h264.push_i420(src_frame, 160, 120, rotation_deg=90)
                    await asyncio.sleep(0.07)
                for _ in range(50):
                    if len(h264_packets) >= 3:
                        break
                    await asyncio.sleep(0.05)
                self.assertGreaterEqual(len(h264_packets), 3)
                first_kind, first_flags, _ = h264_packets[0]
                self.assertEqual(first_kind, WXCM_KIND_H264)
                self.assertEqual(first_flags & 0x01, 0x01)  # First frame must be IDR keyframe
                self.assertEqual(first_flags & 0x0C, 0x04)  # FLAG_ROTATE_90 preserved without pixel transpose

                # Feeding a non-keyframe first must drop it and trigger on_keyframe_needed
                non_kf = next((p for p in h264_packets if not (p[1] & 0x01)), None)
                self.assertIsNotNone(non_kf)
                assert non_kf is not None
                await dec_h264.push_packet(non_kf[0], non_kf[1], non_kf[2])
                self.assertEqual(len(kf_requests), 1)
                self.assertEqual(len(decoded_h264), 0)

                # Feeding IDR + follow-up frames decodes I420 frames and propagates rotation=90
                for k, fl, au in h264_packets:
                    await dec_h264.push_packet(k, fl, au)
                for _ in range(50):
                    if decoded_h264:
                        break
                    await asyncio.sleep(0.05)
                self.assertGreaterEqual(len(decoded_h264), 1)
                out_i420, out_w, out_h, out_rot = decoded_h264[0]
                self.assertEqual((out_w, out_h, out_rot), (160, 120, 90))
                self.assertEqual(len(out_i420), 160 * 120 * 3 // 2)

                # Queue backpressure shedding: flooding beyond max_pending requests a new keyframe
                bp_kf: list[int] = []

                async def on_bp_kf() -> None:
                    bp_kf.append(1)

                bp_dec = FFmpegVideoDecoder(
                    out_width=160, out_height=120, on_frame=on_dec_h264,
                    on_keyframe_needed=on_bp_kf, max_pending=2, keyframe_cooldown=0.0, ffmpeg_path=ffmpeg,
                )
                try:
                    await bp_dec.push_packet(h264_packets[0][0], h264_packets[0][1], h264_packets[0][2])
                    await bp_dec.push_packet(non_kf[0], non_kf[1], non_kf[2])
                    await bp_dec.push_packet(non_kf[0], non_kf[1], non_kf[2])  # exceeds max_pending=2
                    self.assertEqual(len(bp_kf), 1)
                finally:
                    await bp_dec.close()
            finally:
                await enc_h264.close()
                await dec_h264.close()


# ---------------------------------------------------------------------------
# Fakes mirroring ntgcalls v3.0.7 and Telethon MTProto PhoneCall signaling
# ---------------------------------------------------------------------------


class _FakeMediaSource(IntEnum):
    UNKNOWN = 0
    FILE = 1
    SHELL = 2
    FFMPEG = 4
    DEVICE = 8
    DESKTOP = 16
    EXTERNAL = 32


class _FakeStreamMode(IntEnum):
    CAPTURE = 0
    PLAYBACK = 1


class _FakeStreamDevice(IntEnum):
    MICROPHONE = 0
    SPEAKER = 1
    CAMERA = 2
    SCREEN = 3


class _FakeStreamStatus(IntEnum):
    ACTIVE = 0
    PAUSED = 1
    IDLING = 2


@dataclass
class _FakeAudioDescription:
    media_source: int
    sample_rate: int
    channel_count: int
    input: str = "external"
    keep_open: bool = True


@dataclass
class _FakeVideoDescription:
    media_source: int
    width: int
    height: int
    fps: int
    input: str = "external"
    keep_open: bool = True


@dataclass
class _FakeMediaDescription:
    microphone: _FakeAudioDescription | None = None
    speaker: _FakeAudioDescription | None = None
    camera: _FakeVideoDescription | None = None
    screen: _FakeVideoDescription | None = None


@dataclass
class _FakeDhConfig:
    g: int
    p: bytes
    random: bytes


@dataclass
class _FakeAuthParams:
    g_a_or_b: bytes
    key_fingerprint: int


@dataclass
class _FakeRTCServer:
    id: int
    ipv4: str
    ipv6: str
    port: int
    username: str | None = None
    password: str | None = None
    turn: bool = False
    stun: bool = False
    tcp: bool = False
    peer_tag: bytes | None = None


@dataclass
class _FakeFrameData:
    absolute_capture_timestamp_ms: int = 0
    rotation: int = 0
    width: int = 0
    height: int = 0


@dataclass
class _FakeFrame:
    ssrc: int
    data: bytes
    frame_data: _FakeFrameData


@dataclass
class _FakeRemoteSource:
    ssrc: int
    state: int
    device: int


class FakeNTgCallsInstance:
    def __init__(self) -> None:
        self.created_p2p: list[int] = []
        self.stream_sources: dict[tuple[int, int], _FakeMediaDescription] = {}
        self.exchanged: list[tuple[int, bytes, int]] = []
        self.connected_p2p: list[tuple[int, list[_FakeRTCServer], list[str], bool]] = []
        self.stopped: list[int] = []
        self.external_frames: list[tuple[int, int, bytes, _FakeFrameData]] = []
        self.signaling_in: list[tuple[int, bytes]] = []
        self._frames_cb = None
        self._sig_cb = None
        self._remote_cb = None
        self._conn_cb = None

    @staticmethod
    def get_protocol():
        return SimpleNamespace(
            min_layer=92,
            max_layer=92,
            udp_p2p=True,
            udp_reflector=True,
            library_versions=["8.0.0", "4.0.0"],
        )

    def on_frames(self, cb):
        self._frames_cb = cb

    def on_signaling_data(self, cb):
        self._sig_cb = cb

    def on_remote_source_change(self, cb):
        self._remote_cb = cb

    def on_connection_change(self, cb):
        self._conn_cb = cb

    async def create_p2p_call(self, user_id: int) -> None:
        self.created_p2p.append(user_id)

    async def set_stream_sources(self, user_id: int, mode: int, desc: _FakeMediaDescription) -> None:
        self.stream_sources[(user_id, int(mode))] = desc

    async def init_exchange(self, user_id: int, dh_config: _FakeDhConfig, g_a_hash: bytes | None = None) -> bytes:
        return g_a_hash if g_a_hash is not None else (b"\xaa" * 32)

    async def exchange_keys(self, user_id: int, g_a_or_b: bytes, fingerprint: int) -> _FakeAuthParams:
        self.exchanged.append((user_id, g_a_or_b, fingerprint))
        return _FakeAuthParams(g_a_or_b=b"\xbb" * 256, key_fingerprint=fingerprint or 123456789)

    async def connect_p2p(
        self, user_id: int, servers: list[_FakeRTCServer], versions: list[str], p2p_allowed: bool, custom=None
    ) -> None:
        self.connected_p2p.append((user_id, list(servers), list(versions), bool(p2p_allowed)))

    async def send_signaling_data(self, user_id: int, data: bytes) -> None:
        self.signaling_in.append((user_id, data))

    async def send_external_frame(self, user_id: int, device: int, data: bytes, frame_data: _FakeFrameData) -> None:
        self.external_frames.append((user_id, int(device), bytes(data), frame_data))

    async def stop(self, user_id: int) -> None:
        self.stopped.append(user_id)

    def emit_remote_frames(self, user_id: int, device: int, frames: list[_FakeFrame]) -> None:
        if self._frames_cb is not None:
            self._frames_cb(user_id, _FakeStreamMode.PLAYBACK, device, frames)

    def emit_signaling(self, user_id: int, payload: bytes) -> None:
        if self._sig_cb is not None:
            self._sig_cb(user_id, payload)

    def emit_remote_source(self, user_id: int, device: int, state: int, ssrc: int = 1) -> None:
        if self._remote_cb is not None:
            self._remote_cb(user_id, _FakeRemoteSource(ssrc=ssrc, state=state, device=device))


def make_fake_ntgcalls_module(instance: FakeNTgCallsInstance | None = None):
    inst = instance or FakeNTgCallsInstance()
    mod = SimpleNamespace(
        NTgCalls=lambda: inst,
        MediaSource=_FakeMediaSource,
        StreamMode=_FakeStreamMode,
        StreamDevice=_FakeStreamDevice,
        StreamStatus=_FakeStreamStatus,
        AudioDescription=_FakeAudioDescription,
        VideoDescription=_FakeVideoDescription,
        MediaDescription=_FakeMediaDescription,
        DhConfig=_FakeDhConfig,
        AuthParams=_FakeAuthParams,
        RTCServer=_FakeRTCServer,
        FrameData=_FakeFrameData,
        Frame=_FakeFrame,
        RemoteSource=_FakeRemoteSource,
        _instance=inst,
    )
    return mod, inst


class FakeVoipClient:
    """Telethon TelegramClient double for `self.voip_user` supporting auth, contacts, profile, and phone.* RPCs."""

    def __init__(
        self,
        *,
        authorized: bool = False,
        me_id: int = 777,
        first_name: str = "VoIP Line",
        username: str = "voip_helper",
        phone: str = "15550001111",
        need_2fa: bool = False,
    ) -> None:
        self.authorized = authorized
        self.connected = False
        self.logged_out = False
        self.me = SimpleNamespace(id=me_id, first_name=first_name, last_name="", username=username, phone=phone)
        self.need_2fa = need_2fa
        self.expected_code = "54321"
        self.expected_password = "secret-2fa-password"
        self.code_requests: list[str] = []
        self.sign_ins: list[dict] = []
        self.requests: list[object] = []
        self.handlers: list[tuple] = []
        self.entities: dict[object, object] = {}
        self.profile_flood_seconds: int = 0
        self.next_call_id: int = 9001
        self.next_call_hash: int = 888000111

    async def connect(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_me(self):
        return self.me

    async def send_code_request(self, phone: str):
        self.code_requests.append(phone)
        return SimpleNamespace(
            phone_code_hash="hash-123",
            type=types.auth.SentCodeTypeApp(length=5),
        )

    async def sign_in(self, **kw):
        self.sign_ins.append(kw)
        if "password" in kw:
            if kw["password"] != self.expected_password:
                raise errors.PasswordHashInvalidError(request=None)
            self.authorized = True
            return self.me
        if kw.get("code") != self.expected_code:
            raise errors.PhoneCodeInvalidError(request=None)
        if self.need_2fa:
            raise errors.SessionPasswordNeededError(request=None)
        self.authorized = True
        return self.me

    async def qr_login(self):
        client = self
        done = asyncio.Event()

        class _QR:
            url = "tg://login?token=fakevoipqr"
            expires = SimpleNamespace(timestamp=lambda: asyncio.get_running_loop().time() + 60.0)

            async def wait(self, timeout=None):
                await asyncio.wait_for(done.wait(), timeout=timeout)
                if client.need_2fa:
                    raise errors.SessionPasswordNeededError(request=None)
                client.authorized = True
                return client.me

            async def recreate(self):
                return None

        self._pending_qr_done = done
        return _QR()

    async def log_out(self) -> bool:
        self.authorized = False
        self.logged_out = True
        return True

    def add_event_handler(self, callback, event=None) -> None:
        self.handlers.append((callback, event))

    async def run_until_disconnected(self) -> None:
        await asyncio.Event().wait()

    async def get_input_entity(self, peer):
        if peer in self.entities:
            return self.entities[peer]
        raise ValueError(f"Could not find the input entity for {peer!r}")

    async def __call__(self, req):
        self.requests.append(req)
        rname = type(req).__name__
        if rname == "UpdateProfileRequest":
            if self.profile_flood_seconds > 0:
                err = errors.FloodWaitError(request=req, capture=self.profile_flood_seconds)
                err.seconds = self.profile_flood_seconds
                raise err
            if req.first_name is not None:
                self.me.first_name = req.first_name
            if req.last_name is not None:
                self.me.last_name = req.last_name
            return self.me
        if rname == "GetDhConfigRequest":
            return types.messages.DhConfig(g=3, p=b"\xff" * 256, version=1, random=b"\x11" * 256)
        if rname == "ImportContactsRequest":
            users = []
            for idx, c in enumerate(req.contacts, start=1):
                uid = 999 if "999" in c.phone else (777 + idx)
                ah = 555000999 if uid == 999 else (555000000 + uid)
                self.entities[uid] = types.InputPeerUser(user_id=uid, access_hash=ah)
                users.append(types.User(id=uid, access_hash=ah, first_name=c.first_name, phone=c.phone))
            return SimpleNamespace(users=users, imported=[])
        if rname == "AddContactRequest":
            return SimpleNamespace(users=[])
        if rname == "RequestCallRequest":
            cid = self.next_call_id
            chash = self.next_call_hash
            self.next_call_id += 1
            return types.phone.PhoneCall(
                phone_call=types.PhoneCallWaiting(
                    id=cid,
                    access_hash=chash,
                    date=1700000000,
                    admin_id=self.me.id,
                    participant_id=getattr(req.user_id, "user_id", 999),
                    protocol=req.protocol,
                ),
                users=[],
            )
        if rname == "ConfirmCallRequest":
            conn = types.PhoneConnectionWebrtc(
                id=1,
                ip="149.154.167.91",
                ipv6="",
                port=32000,
                username="tguser",
                password="tgpass",
                turn=True,
                stun=True,
            )
            return types.phone.PhoneCall(
                phone_call=types.PhoneCall(
                    id=req.peer.id,
                    access_hash=req.peer.access_hash,
                    date=1700000000,
                    admin_id=self.me.id,
                    participant_id=999,
                    g_a_or_b=req.g_a,
                    key_fingerprint=req.key_fingerprint,
                    protocol=req.protocol,
                    connections=[conn],
                    start_date=1700000001,
                    p2p_allowed=True,
                ),
                users=[],
            )
        if rname == "AcceptCallRequest":
            return types.phone.PhoneCall(
                phone_call=types.PhoneCallWaiting(
                    id=req.peer.id,
                    access_hash=req.peer.access_hash,
                    date=1700000000,
                    admin_id=999,
                    participant_id=self.me.id,
                    protocol=req.protocol,
                ),
                users=[],
            )
        if rname in ("DiscardCallRequest", "ReceivedCallRequest", "SendSignalingDataRequest", "SaveCallDebugRequest"):
            return True
        return SimpleNamespace(updates=[], users=[])

    async def fire_raw(self, update) -> None:
        for cb, ev in list(self.handlers):
            if ev is not None and type(ev).__name__ == "Raw":
                await cb(update)

    async def fire_private_msg(self, sender_id: int, access_hash: int, text: str = "hi") -> None:
        self.entities[sender_id] = types.InputPeerUser(user_id=sender_id, access_hash=access_hash)
        ev_obj = SimpleNamespace(
            is_private=True,
            sender_id=sender_id,
            chat_id=sender_id,
            raw_text=text,
            sender=types.User(id=sender_id, access_hash=access_hash, first_name="Owner"),
            get_input_sender=lambda: asyncio.sleep(0, result=types.InputPeerUser(user_id=sender_id, access_hash=access_hash)),
        )
        for cb, ev in list(self.handlers):
            if ev is not None and type(ev).__name__ == "NewMessage":
                await cb(ev_obj)


def _private_ev(sender_id: int, text: str, *, deleted: list[int] | None = None, msg_id: int = 50):
    replies: list[tuple[str, dict]] = []

    async def reply(body: str, **kw):
        replies.append((body, kw))
        return SimpleNamespace(id=len(replies) + 100, text=body, kwargs=kw)

    async def delete():
        if deleted is not None:
            deleted.append(msg_id)

    ev = SimpleNamespace(
        id=msg_id,
        sender_id=sender_id,
        chat_id=sender_id,
        raw_text=text,
        message=SimpleNamespace(id=msg_id, message=text, chat_shared=None),
        reply=reply,
        respond=reply,
        delete=delete,
        _replies=replies,
    )
    return ev


class _RecordingFakeUser(FakeUser):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[object] = []

    async def __call__(self, request):
        self.requests.append(request)
        if type(request).__name__ in ("ImportContactsRequest", "AddContactRequest"):
            return SimpleNamespace(users=[], imported=[])
        return await super().__call__(request)


class VoipLoginAndSlimTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.user_client = _RecordingFakeUser()
        self.user_client.me = SimpleNamespace(
            id=999, first_name="MainOwner", last_name="", username="main_owner", phone="15559990000"
        )

        async def _user_get_me():
            return self.user_client.me

        self.user_client.get_me = _user_get_me
        self.voip_client = FakeVoipClient(authorized=False, me_id=777, need_2fa=True)
        self.ntg_mod, self.ntg = make_fake_ntgcalls_module()
        self.b = Bridge(
            cfg,
            user_client=self.user_client,
            bot_client=FakeBot(),
            voip_client=self.voip_client,
            ntg_module=self.ntg_mod,
        )
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.bot_me = SimpleNamespace(username="mybot", id=10)
        self.b.tg_ready.set()
        self.b.owner_id = 999
        self.b.me = self.user_client.me

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_voip_keypad_2fa_login_and_mutual_contact_pairing(self):
        # 1) /voip opens login wizard when unauthorized
        ev0 = _private_ev(999, "/voip")
        await self.b.on_bot_private(ev0)
        self.assertIn("话务", ev0._replies[-1][0])

        # 2) Tap voip:phone -> enter secondary phone -> tap digits 5-4-3-2-1 on inline keypad -> submit
        cb_phone = _CallbackEvent(999, b"voip:phone")
        await self.b.on_bot_callback(cb_phone)
        ev_phone = _private_ev(999, "+1 555 000 1111")
        await self.b.on_bot_private(ev_phone)
        self.assertEqual(self.voip_client.code_requests, ["+15550001111"])

        for d in "54321":
            await self.b.on_bot_callback(_CallbackEvent(999, f"voip:k:{d}".encode()))
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:k:submit"))

        # 3) 2FA password step deletes user's password message immediately and completes login
        deleted_ids: list[int] = []
        ev_pw = _private_ev(999, "secret-2fa-password", deleted=deleted_ids, msg_id=88)
        await self.b.on_bot_private(ev_pw)
        self.assertEqual(deleted_ids, [88])
        self.assertTrue(self.voip_client.authorized)
        self.assertTrue(self.b.voip_ready)

        # 4) Mutual contacts imported on both voip_user and self.user in groups mode
        voip_req_names = [type(r).__name__ for r in self.voip_client.requests]
        user_req_names = [type(r).__name__ for r in self.user_client.requests]
        self.assertIn("ImportContactsRequest", voip_req_names)
        self.assertIn("ImportContactsRequest", user_req_names)

        # 5) Pause / resume and test ring via panel callbacks
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:toggle"))
        self.assertFalse(self.b.voip_ready)
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:toggle"))
        self.assertTrue(self.b.voip_ready)

        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:test"))
        await asyncio.sleep(0.05)
        req_calls = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"]
        self.assertEqual(len(req_calls), 1)
        self.assertFalse(req_calls[0].video)

        # Answering the test ring confirms the call, connects P2P, and plays chime PCM frames
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=9001,
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_calls[0].protocol,
                )
            )
        )
        await asyncio.sleep(0.06)
        self.assertTrue(any(type(r).__name__ == "ConfirmCallRequest" for r in self.voip_client.requests))
        self.assertEqual(len(self.ntg.connected_p2p), 1)
        self.assertGreaterEqual(len(self.ntg.external_frames), 1)

        # 6) Logout unbinds secondary account cleanly
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:logout"))
        self.assertTrue(self.voip_client.logged_out)
        self.assertFalse(self.b.voip_ready)

    async def test_voip_rejects_self_owner_account_and_logs_out(self):
        # Secondary client mistakenly logs into owner_id (999) itself
        self.voip_client.me.id = 999
        self.voip_client.need_2fa = False
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:phone"))
        await self.b.on_bot_private(_private_ev(999, "+15559990000"))
        for d in "54321":
            await self.b.on_bot_callback(_CallbackEvent(999, f"voip:k:{d}".encode()))
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:k:submit"))

        self.assertTrue(self.voip_client.logged_out)
        self.assertFalse(self.b.voip_ready)
        texts = [m.text for m in self.b.bot.sent if m.text]
        self.assertTrue(any("主号自己" in t for t in texts))

    async def test_topics_mode_qr_login_and_owner_dm_activates_access_hash(self):
        # Topics mode: user_client is None, so owner sends 1 DM to voip_user to activate access_hash
        cfg_topics = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(mode="topics", forum_chat=-100123456),
            Path(self.tmp.name) / "topics.toml",
        )
        voip_c = FakeVoipClient(authorized=False, me_id=778, need_2fa=False)
        ntg_mod, _ = make_fake_ntgcalls_module()
        bt = Bridge(cfg_topics, user_client=None, bot_client=FakeBot(), voip_client=voip_c, ntg_module=ntg_mod)
        await bt.wx.http.aclose()
        bt.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler))
        bt.bot_me = SimpleNamespace(username="mybot", id=10)
        bt.tg_ready.set()
        bt.owner_id = 999
        try:
            await bt.on_bot_callback(_CallbackEvent(999, b"voip:qr"))
            for _ in range(30):
                if hasattr(voip_c, "_pending_qr_done"):
                    break
                await asyncio.sleep(0.01)
            voip_c._pending_qr_done.set()
            await asyncio.sleep(0.05)

            self.assertTrue(voip_c.authorized)
            # Not ready yet because topics mode has no self.user and voip_user doesn't know owner_id's access_hash yet
            self.assertFalse(bt.voip_ready)

            # Owner sends "hi" to @voip_helper -> immediately caches access_hash and activates VoIP!
            await voip_c.fire_private_msg(999, access_hash=444555666, text="hi")
            self.assertTrue(bt.voip_ready)
            self.assertEqual(bt.store.get("voip_owner_access_hash"), "444555666")
            self.assertTrue(any("已激活" in (m.text or "") for m in bt.bot.sent))
        finally:
            await bt.close()
            bt.store.db.close()

    def test_slim_telethon_retains_all_voip_tl_requests(self):
        import ast

        bridge_dir = Path(__file__).resolve().parent.parent / "bridge"
        referenced: set[str] = set()
        for py in bridge_dir.rglob("*.py"):
            referenced.update(_slim_telethon._collect_identifiers(ast.parse(py.read_text(encoding="utf-8"))))
        required = {
            "GetDhConfigRequest",
            "GetCallConfigRequest",
            "RequestCallRequest",
            "AcceptCallRequest",
            "ConfirmCallRequest",
            "ReceivedCallRequest",
            "DiscardCallRequest",
            "SendSignalingDataRequest",
            "SaveCallDebugRequest",
            "UpdateProfileRequest",
            "ImportContactsRequest",
            "AddContactRequest",
        }
        missing = required - referenced
        self.assertEqual(missing, set(), f"Missing static TLRequest references for _slim_telethon: {missing}")


if __name__ == "__main__":
    unittest.main()
