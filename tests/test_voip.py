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
from bridge.wechat import WXCM_KIND_H264, WXCM_KIND_JPEG, WXCM_KIND_PCM_S16LE, decode_wxcm_frame
from bridge.voip_media import (
    AnnexBSplitter,
    ConferenceAudioMixer,
    FFmpegVideoDecoder,
    FFmpegVideoEncoder,
    PcmFrameSlicer,
    RingbackToneGenerator,
    UplinkBacklogTrimmer,
    composite_i420_grid,
    ffmpeg_supports_libx264,
    pcm_peak,
    rotation_to_wxcm_flag,
    wxcm_flag_to_rotation,
)
from tests.fakes import (
    FakeBot,
    FakeDaemon,
    FakeUser,
    _CallbackEvent,
    _FakeCallsSocket,
    _FakeMediaSocket,
    _button_urls,
    tg_event,
)


class VoipConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = BridgeConfig()
        self.assertTrue(cfg.voip_calls)
        self.assertEqual(cfg.voip_video_codec, "h264")
        self.assertEqual(cfg.voip_video_quality, "720p")
        self.assertTrue(cfg.voip_dynamic_name)
        self.assertTrue(cfg.voip_restore_name)

    def test_toml_and_env_overrides_and_codec_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                '[wechat]\ntoken = "wx-secret"\n'
                '[telegram]\nbot_token = "123:abc"\n'
                '[bridge]\nvoip_calls = false\nvoip_video_codec = "MJPEG"\n'
                'voip_video_quality = "FHD"\nvoip_dynamic_name = false\n'
                'voip_restore_name = false\n',
                encoding="utf-8",
            )
            loaded = load_config(toml_path, environ={})
            self.assertFalse(loaded.bridge.voip_calls)
            self.assertEqual(loaded.bridge.voip_video_codec, "jpeg")
            self.assertEqual(loaded.bridge.voip_video_quality, "1080p")
            self.assertFalse(loaded.bridge.voip_dynamic_name)
            self.assertFalse(loaded.bridge.voip_restore_name)

            overridden = load_config(
                toml_path,
                environ={
                    "VOIP_CALLS": "true",
                    "VOIP_VIDEO_CODEC": "OFF",
                    "VOIP_VIDEO_QUALITY": "480",
                    "VOIP_DYNAMIC_NAME": "1",
                    "VOIP_RESTORE_NAME": "true",
                },
            )
            self.assertTrue(overridden.bridge.voip_calls)
            self.assertEqual(overridden.bridge.voip_video_codec, "off")
            self.assertEqual(overridden.bridge.voip_video_quality, "480p")
            self.assertTrue(overridden.bridge.voip_dynamic_name)
            self.assertTrue(overridden.bridge.voip_restore_name)

        self.assertEqual(BridgeConfig(voip_video_quality="1080").voip_video_quality, "1080p")
        self.assertEqual(BridgeConfig(voip_video_quality="HD").voip_video_quality, "720p")
        self.assertEqual(BridgeConfig(voip_video_quality="SD").voip_video_quality, "480p")

    def test_invalid_values_rejected(self):
        with self.assertRaises(ValueError):
            BridgeConfig(voip_calls="yes")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BridgeConfig(voip_dynamic_name=1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BridgeConfig(voip_restore_name=1)  # type: ignore[arg-type]
        for bad_codec in ("vp9", "hevc", "", "true"):
            with self.assertRaises(ValueError, msg=f"codec {bad_codec!r} should fail"):
                BridgeConfig(voip_video_codec=bad_codec)
        with self.assertRaises(ValueError):
            BridgeConfig(voip_video_codec=True)  # type: ignore[arg-type]
        for bad_q in ("4k", "2160p", "", "ultra"):
            with self.assertRaises(ValueError, msg=f"quality {bad_q!r} should fail"):
                BridgeConfig(voip_video_quality=bad_q)
        with self.assertRaises(ValueError):
            BridgeConfig(voip_video_quality=1080)  # type: ignore[arg-type]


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
    def test_composite_i420_grid_layouts_rotation_and_dark_background(self):
        def _solid_i420(w: int, h: int, y_val: int) -> bytes:
            uv_n = (w // 2) * (h // 2)
            return bytes([y_val]) * (w * h) + (b"\x80" * (uv_n * 2))

        def _sample_yuv(buf: bytes, w: int, h: int, x: int, y: int) -> tuple[int, int, int]:
            y_sz = w * h
            uv_w = w // 2
            uv_sz = uv_w * (h // 2)
            yv = buf[y * w + x]
            uv_idx = (y // 2) * uv_w + (x // 2)
            return yv, buf[y_sz + uv_idx], buf[y_sz + uv_sz + uv_idx]

        # 1) Single tile -> exact zero-copy native aspect-ratio passthrough (preserves rotation_deg)
        t_single = _make_i420_quadrant_frame(320, 180, top_left_y=210, other_y=50)
        out1, w1, h1, r1 = composite_i420_grid([(t_single, 320, 180, 90)], max_width=720, max_height=1280)
        self.assertIs(out1, t_single)
        self.assertEqual((w1, h1, r1), (320, 180, 90))

        # 2) Two tiles -> 1x2 vertical split (upright rot=0), rotating 90 CW portrait tile & neutral dark charcoal margins
        top_tile = _solid_i420(320, 240, 220)
        bot_rot90 = _make_i420_quadrant_frame(320, 180, top_left_y=200, other_y=44)
        out2, w2, h2, r2 = composite_i420_grid(
            [(top_tile, 320, 240, 0), (bot_rot90, 320, 180, 90)],
            max_width=640,
            max_height=960,
        )
        self.assertEqual((w2, h2, r2), (640, 960, 0))
        self.assertEqual(len(out2), w2 * h2 * 3 // 2)
        top_y, top_u, top_v = _sample_yuv(out2, w2, h2, w2 // 2, h2 // 4)
        self.assertAlmostEqual(top_y, 220, delta=2)
        self.assertEqual((top_u, top_v), (128, 128))
        margin_y, margin_u, margin_v = _sample_yuv(out2, w2, h2, 16, h2 * 3 // 4)
        self.assertEqual((margin_y, margin_u, margin_v), (18, 128, 128))
        upright_tr_y, _, _ = _sample_yuv(out2, w2, h2, w2 // 2 + 40, h2 // 2 + 80)
        upright_tl_y, _, _ = _sample_yuv(out2, w2, h2, w2 // 2 - 40, h2 // 2 + 80)
        self.assertGreater(upright_tr_y, 180)
        self.assertLess(upright_tl_y, 65)

        # 3) Three tiles -> 2x2 grid with 3rd tile centered horizontally on bottom row
        out3, w3, h3, r3 = composite_i420_grid(
            [
                (_solid_i420(160, 120, 90), 160, 120, 0),
                (_solid_i420(160, 120, 150), 160, 120, 0),
                (_solid_i420(160, 120, 210), 160, 120, 0),
            ],
            max_width=480,
            max_height=640,
        )
        self.assertEqual(r3, 0)
        self.assertEqual(len(out3), w3 * h3 * 3 // 2)
        self.assertAlmostEqual(_sample_yuv(out3, w3, h3, w3 // 4, h3 // 4)[0], 90, delta=2)
        self.assertAlmostEqual(_sample_yuv(out3, w3, h3, w3 * 3 // 4, h3 // 4)[0], 150, delta=2)
        self.assertAlmostEqual(_sample_yuv(out3, w3, h3, w3 // 2, h3 * 3 // 4)[0], 210, delta=2)
        self.assertEqual(_sample_yuv(out3, w3, h3, 8, h3 * 3 // 4), (18, 128, 128))

        # 4) Four tiles -> full 2x2 quadrants including 180 and 270 degree rotation normalization
        t_rot180 = _make_i420_quadrant_frame(160, 120, top_left_y=232, other_y=60)
        t_rot270 = _make_i420_quadrant_frame(160, 120, top_left_y=224, other_y=56)
        out4, w4, h4, r4 = composite_i420_grid(
            [
                (_solid_i420(160, 120, 80), 160, 120, 0),
                (_solid_i420(160, 120, 136), 160, 120, 0),
                (t_rot180, 160, 120, 180),
                (t_rot270, 160, 120, 270),
            ],
            max_width=640,
            max_height=720,
        )
        self.assertEqual(r4, 0)
        self.assertAlmostEqual(_sample_yuv(out4, w4, h4, w4 // 4, h4 // 4)[0], 80, delta=2)
        self.assertAlmostEqual(_sample_yuv(out4, w4, h4, w4 * 3 // 4, h4 // 4)[0], 136, delta=2)
        self.assertGreater(_sample_yuv(out4, w4, h4, w4 * 3 // 8, h4 * 3 // 4 + 40)[0], 200)
        self.assertGreater(_sample_yuv(out4, w4, h4, w4 // 2 + 60, h4 * 3 // 4 + 40)[0], 195)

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

    def test_uplink_backlog_trimmer_jitter_grace_prevents_false_consonant_drops(self):
        """A 1.0x real-time stream experiencing 160ms jitter pauses + catch-up bursts must drop 0 quiet consonants."""
        trimmer = UplinkBacklogTrimmer(sample_rate=16000, soft_ms=120.0, hard_ms=300.0, quiet_peak=400)
        stall_starts = (2.00, 3.80, 5.60, 7.40, 9.20)
        for idx in range(500):  # 500 * 20ms = 10.0s @ exact 1.0x real-time
            ideal_t = 1.0 + idx * 0.020
            arrive_t = ideal_t
            for st in stall_starts:
                if st <= ideal_t < st + 0.160:
                    arrive_t = st + 0.160
                    break
            peak = 220 if (idx % 4 == 3) else 5000  # every 4th 20ms chunk is a quiet consonant (<400)
            trimmer.should_drop(320, peak, now=arrive_t)
        self.assertEqual(
            trimmer.trimmed_samples,
            0,
            f"1.0x real-time uplink falsely dropped {trimmer.trimmed_samples} consonant samples after jitter pauses",
        )

        # Genuine clock-overrun surplus burst (+520ms at once) must still trim above watermarks
        for idx in range(26):
            trimmer.should_drop(320, 220 if (idx % 2 == 0) else 5000, now=12.0)
        self.assertGreater(trimmer.trimmed_samples, 0)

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

    def test_conference_audio_mixer_single_track_linear_fast_resume_and_elastic_catchup(self):
        """Single loud track stays linear (no tanh distortion), packet-loss gaps crossfade, and surplus drains smoothly."""
        import math

        mixer = ConferenceAudioMixer(sample_rate=16000, frame_samples=160, start_buffer_ms=80.0)
        loud_single = array.array("h", [24000] * (160 * 10)).tobytes()  # 100ms >= 80ms
        mixer.push_track(1, loud_single, now=1.0)
        _ = mixer.mix_frame(now=1.0)  # activation frame (may apply short fade-in)
        f1 = array.array("h")
        f1.frombytes(mixer.mix_frame(now=1.01))
        self.assertEqual(list(f1), [24000] * 160, "Single active speaker >16384 must not suffer tanh distortion")

        # Two loud speakers together (24000 + 15000 = 39000 > 32767) still soft-clip smoothly without wraparound
        mixer.push_track(1, loud_single, now=1.02)
        mixer.push_track(2, array.array("h", [15000] * (160 * 10)).tobytes(), now=1.02)
        f_two = array.array("h")
        f_two.frombytes(mixer.mix_frame(now=1.02))
        self.assertGreater(max(f_two), 24000)
        self.assertLessEqual(max(f_two), 32767)
        mixer.remove_track(2)
        f_back = array.array("h")
        f_back.frombytes(mixer.mix_frame(now=1.03))
        self.assertEqual(list(f_back), [24000] * 160)

        # Mid-phrase brief underrun (10ms dry) fast-resumes immediately on next 40ms packet (<80ms start_buffer_ms),
        # even when the last sample before running dry lands exactly on a zero crossing (e.g. 500 Hz sine at sample 1280).
        mixer.clear()
        ac_zero_end = array.array(
            "h",
            [round(10000.0 * math.sin(2.0 * math.pi * 500.0 * (i + 1) / 16000.0)) for i in range(160 * 8)],
        )
        self.assertEqual(ac_zero_end[-1], 0)
        mixer.push_track(1, ac_zero_end.tobytes(), now=2.0)
        for step in range(9):  # 8 active frames + 1 underrun frame
            mixer.mix_frame(now=2.0 + step * 0.01)
        mixer.push_track(1, ac_zero_end[:640].tobytes(), now=2.10)
        resumed = mixer.mix_frame(now=2.10)
        self.assertGreaterEqual(pcm_peak(resumed), 9500, "Mid-phrase underrun at zero crossing should fast-resume")

        # WXCM sequence gap (packet loss) crossfades smoothly instead of popping +12000 -> -12000 in 1 sample
        mixer.clear()
        mixer.push_track(1, array.array("h", [12000] * (160 * 8)).tobytes(), now=3.0, sequence=10)
        mixer.push_track(1, array.array("h", [-12000] * (160 * 4)).tobytes(), now=3.04, sequence=12)
        joined = array.array("h")
        for step in range(11):
            joined.frombytes(mixer.mix_frame(now=3.04 + step * 0.01))
        max_step = max(abs(joined[i] - joined[i - 1]) for i in range(1, len(joined)))
        self.assertLess(max_step, 5000, f"Sequence-gap packet loss caused {max_step} click discontinuity")

        # Surplus jitter backlog (340ms < 400ms max_backlog_ms) drains smoothly via elastic ~1.015x interpolation
        mixer.clear()
        pos = 0

        def _tone_chunk(n_samples: int) -> bytes:
            nonlocal pos
            raw = array.array(
                "h",
                [round(10000 * math.sin(2.0 * math.pi * 200.0 * (pos + i) / 16000.0)) for i in range(n_samples)],
            ).tobytes()
            pos += n_samples
            return raw

        mixer.push_track(1, _tone_chunk(5440), now=4.0)  # 340ms = 34 frames
        drained = array.array("h")
        for step in range(160):  # 1.6s of 1.0x steady inflow (160 in per frame)
            t_now = 4.0 + step * 0.01
            drained.frombytes(mixer.mix_frame(now=t_now))
            mixer.push_track(1, _tone_chunk(160), now=t_now)
        rem_frames = 0
        while True:
            tail = mixer.mix_frame(now=5.7 + rem_frames * 0.01)
            if pcm_peak(tail) < 200:
                break
            drained.frombytes(tail)
            rem_frames += 1
            self.assertLess(rem_frames, 50)
        self.assertLessEqual(rem_frames, 32, f"Surplus jitter backlog did not drain ({rem_frames} frames left)")
        max_elastic_step = max(abs(drained[i] - drained[i - 1]) for i in range(20, len(drained) - 20))
        self.assertLess(max_elastic_step, 1200, f"Elastic catch-up introduced {max_elastic_step} discontinuity")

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
            self.assertEqual((dw, dh, drot), (120, 160, 0))
            self.assertEqual(len(raw_out), 120 * 160 * 3 // 2)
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

                # Even a strict 3-packet burst (IDR + 2 tiny 16B static P-frames, matching Linux pipe2 coalescing when
                # len(h264_packets)==3) must exit FFmpeg startup probing and decode >=1 frame, and subsequent steady-state
                # 4-zero-byte P-frames (#3+) must continue decoding cleanly without 4 KiB padding.
                for _ in range(3):
                    await enc_h264.push_i420(src_frame, 160, 120, rotation_deg=90)
                    await asyncio.sleep(0.07)
                for _ in range(40):
                    if len(h264_packets) >= 6:
                        break
                    await asyncio.sleep(0.05)
                self.assertGreaterEqual(len(h264_packets), 6)

                for burst_round in range(12):
                    three_pkt_dec_out: list[tuple[int, int, int]] = []

                    async def on_dec_3pkt(
                        i420: bytes, w: int, h: int, rot: int, _out: list[tuple[int, int, int]] = three_pkt_dec_out
                    ) -> None:
                        _out.append((w, h, rot))

                    dec_3pkt = FFmpegVideoDecoder(
                        out_width=160,
                        out_height=120,
                        on_frame=on_dec_3pkt,
                        ffmpeg_path=ffmpeg,
                    )
                    try:
                        for k, fl, au in h264_packets[:3]:
                            await dec_3pkt.push_packet(k, fl, au)
                        for _ in range(15):
                            if three_pkt_dec_out:
                                break
                            await asyncio.sleep(0.03)
                        self.assertGreaterEqual(
                            len(three_pkt_dec_out),
                            1,
                            f"round {burst_round}: 3-packet 160x120 H.264 burst hung inside FFmpeg startup probing",
                        )
                        for k, fl, au in h264_packets[3:6]:
                            await dec_3pkt.push_packet(k, fl, au)
                        for _ in range(15):
                            if len(three_pkt_dec_out) >= 4:
                                break
                            await asyncio.sleep(0.03)
                        self.assertGreaterEqual(
                            len(three_pkt_dec_out),
                            4,
                            f"round {burst_round}: coalesced steady-state H.264 burst stalled at {len(three_pkt_dec_out)} frames",
                        )
                    finally:
                        await dec_3pkt.close()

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


class _FakeVideoRotation(IntEnum):
    VIDEO_ROTATION_0 = 0
    VIDEO_ROTATION_90 = 90
    VIDEO_ROTATION_180 = 180
    VIDEO_ROTATION_270 = 270


@dataclass
class _FakeAudioDescription:
    media_source: int
    sample_rate: int
    channel_count: int
    input: str
    keep_open: bool


@dataclass
class _FakeVideoDescription:
    media_source: int
    width: int
    height: int
    fps: int
    input: str
    keep_open: bool


@dataclass
class _FakeMediaDescription:
    # Real ntgcalls v3 pybind11 binding exposes no defaults: all 4 arguments are required.
    microphone: _FakeAudioDescription | None
    speaker: _FakeAudioDescription | None
    camera: _FakeVideoDescription | None
    screen: _FakeVideoDescription | None


@dataclass
class _FakeDhConfig:
    g: int
    p: bytes
    random: bytes


@dataclass
class _FakeAuthParams:
    key_fingerprint: int
    g_a_or_b: bytes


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


class _FakeFrameData:
    """Matches ntgcalls v3 pybind11 overloads: FrameData() or FrameData(ts, VideoRotation, w, h)."""

    def __init__(
        self,
        absolute_capture_timestamp_ms: int | None = None,
        rotation: _FakeVideoRotation | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        if absolute_capture_timestamp_ms is None and rotation is None and width is None and height is None:
            self.absolute_capture_timestamp_ms = 0
            self.rotation = _FakeVideoRotation.VIDEO_ROTATION_0
            self.width = 0
            self.height = 0
            return
        if not isinstance(rotation, _FakeVideoRotation):
            raise TypeError(
                "__init__(): incompatible constructor arguments: rotation must be VideoRotation, "
                f"got {type(rotation).__name__}"
            )
        if absolute_capture_timestamp_ms is None or width is None or height is None:
            raise TypeError("__init__(): incompatible constructor arguments")
        self.absolute_capture_timestamp_ms = int(absolute_capture_timestamp_ms)
        self.rotation = rotation
        self.width = int(width)
        self.height = int(height)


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
        return (b"\xdd" * 256) if g_a_hash is not None else (b"\xaa" * 32)

    async def exchange_keys(self, user_id: int, g_a_or_b: bytes, fingerprint: int) -> _FakeAuthParams:
        self.exchanged.append((user_id, g_a_or_b, fingerprint))
        return _FakeAuthParams(key_fingerprint=fingerprint or 123456789, g_a_or_b=b"\xbb" * 256)

    async def connect_p2p(
        self, user_id: int, servers: list[_FakeRTCServer], versions: list[str], p2p_allowed: bool, custom=None
    ) -> None:
        self.connected_p2p.append((user_id, list(servers), list(versions), bool(p2p_allowed)))

    async def send_signaling_data(self, user_id: int, data: bytes) -> None:
        self.signaling_in.append((user_id, data))

    async def send_external_frame(self, user_id: int, device: int, data: bytes, frame_data: _FakeFrameData) -> None:
        if int(device) == int(_FakeStreamDevice.MICROPHONE):
            cap_desc = self.stream_sources.get((user_id, int(_FakeStreamMode.CAPTURE)))
            mic_cfg = getattr(cap_desc, "microphone", None) if cap_desc is not None else None
            if mic_cfg is None or int(mic_cfg.media_source) != int(_FakeMediaSource.EXTERNAL):
                raise ValueError("External source not initialized for CAPTURE.microphone")
            expected_bytes = (int(mic_cfg.sample_rate) * 2 // 100) * int(mic_cfg.channel_count)
            if len(data) != expected_bytes:
                raise ValueError(
                    f"ntgcalls AudioStreamer expects exact 10ms frame ({expected_bytes} bytes @ "
                    f"{mic_cfg.sample_rate}Hz), got {len(data)} bytes"
                )
        elif int(device) == int(_FakeStreamDevice.CAMERA):
            cap_desc = self.stream_sources.get((user_id, int(_FakeStreamMode.CAPTURE)))
            cam_cfg = getattr(cap_desc, "camera", None) if cap_desc is not None else None
            if cam_cfg is None or int(cam_cfg.media_source) != int(_FakeMediaSource.EXTERNAL):
                raise ValueError("External source not initialized for CAPTURE.camera")
            w = int(frame_data.width) if int(frame_data.width) > 0 else int(cam_cfg.width)
            h = int(frame_data.height) if int(frame_data.height) > 0 else int(cam_cfg.height)
            if w <= 0 or h <= 0 or (w & 1) or (h & 1):
                raise ValueError(f"ntgcalls I420ImageData requires positive even dimensions, got {w}x{h}")
            expected_bytes = w * h * 3 // 2
            if len(data) != expected_bytes:
                raise ValueError(
                    f"ntgcalls I420ImageData expects {expected_bytes} bytes for {w}x{h}, got {len(data)} bytes"
                )
        self.external_frames.append((user_id, int(device), bytes(data), frame_data))

    async def stop(self, user_id: int) -> None:
        self.stopped.append(user_id)

    @staticmethod
    def _scale_i420(raw: bytes, src_w: int, src_h: int, dst_w: int, dst_h: int) -> bytes:
        """Mirror `libyuv::I420Scale` in `ntgcalls/src/media/video_receiver.cpp`."""
        src_cw = (src_w + 1) // 2
        src_ch = (src_h + 1) // 2
        src_y_sz = src_w * src_h
        src_uv_sz = src_cw * src_ch
        if len(raw) < src_y_sz + src_uv_sz * 2:
            return raw
        y_src = memoryview(raw)[:src_y_sz]
        u_src = memoryview(raw)[src_y_sz:src_y_sz + src_uv_sz]
        v_src = memoryview(raw)[src_y_sz + src_uv_sz:src_y_sz + src_uv_sz * 2]

        dst_cw = (dst_w + 1) // 2
        dst_ch = (dst_h + 1) // 2
        y_dst = bytearray(dst_w * dst_h)
        u_dst = bytearray(dst_cw * dst_ch)
        v_dst = bytearray(dst_cw * dst_ch)
        x_map = [(x * src_w) // dst_w for x in range(dst_w)]
        for dy in range(dst_h):
            sy_off = ((dy * src_h) // dst_h) * src_w
            dy_off = dy * dst_w
            for dx in range(dst_w):
                y_dst[dy_off + dx] = y_src[sy_off + x_map[dx]]
        cx_map = [(x * src_cw) // dst_cw for x in range(dst_cw)]
        for dy in range(dst_ch):
            sy_off = ((dy * src_ch) // dst_ch) * src_cw
            dy_off = dy * dst_cw
            for dx in range(dst_cw):
                si = sy_off + cx_map[dx]
                u_dst[dy_off + dx] = u_src[si]
                v_dst[dy_off + dx] = v_src[si]
        return bytes(y_dst) + bytes(u_dst) + bytes(v_dst)

    def emit_remote_frames(self, user_id: int, device: int, frames: list[_FakeFrame]) -> None:
        play_desc = self.stream_sources.get((user_id, int(_FakeStreamMode.PLAYBACK)))
        if int(device) == int(_FakeStreamDevice.MICROPHONE):
            mic_play = getattr(play_desc, "microphone", None) if play_desc is not None else None
            if mic_play is None or int(mic_play.media_source) != int(_FakeMediaSource.EXTERNAL):
                return
        elif int(device) == int(_FakeStreamDevice.SPEAKER):
            return
        elif int(device) == int(_FakeStreamDevice.CAMERA):
            cam_play = getattr(play_desc, "camera", None) if play_desc is not None else None
            if cam_play is None or int(cam_play.media_source) != int(_FakeMediaSource.EXTERNAL):
                return
            delivered: list[_FakeFrame] = []
            for f in frames:
                fd = f.frame_data
                sw, sh = int(fd.width), int(fd.height)
                nw = sw if int(cam_play.width) <= 0 else int(cam_play.width)
                nh = sh if int(cam_play.height) <= 0 else int(cam_play.height)
                raw = f.data
                if sw > 0 and sh > 0 and nw > 0 and nh > 0 and (nw, nh) != (sw, sh):
                    raw = self._scale_i420(raw, sw, sh, nw, nh)
                delivered.append(
                    _FakeFrame(
                        ssrc=f.ssrc,
                        data=raw,
                        frame_data=_FakeFrameData(fd.absolute_capture_timestamp_ms, fd.rotation, nw, nh),
                    )
                )
            frames = delivered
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
        VideoRotation=_FakeVideoRotation,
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
        self.session: object | None = object()

    async def connect(self) -> None:
        if self.session is None:
            raise ValueError("TelegramClient instance cannot be reused after logging out")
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
        self.connected = False
        self.session = None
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
        if getattr(self, "before_request", None) is not None:
            await self.before_request(req)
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
        self.b.bot_input = object()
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
        pw_prompt_msg = self.b.bot.sent[-1]
        self.assertIn("两步验证密码", pw_prompt_msg.text)

        # 3) 2FA password step deletes user's password message and bot's prompt immediately on login success
        deleted_ids: list[int] = []
        ev_pw = _private_ev(999, "secret-2fa-password", deleted=deleted_ids, msg_id=88)
        await self.b.on_bot_private(ev_pw)
        self.assertEqual(deleted_ids, [88])
        self.assertIn(pw_prompt_msg.id, self.b.bot.deleted)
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

    async def test_voip_qr_2fa_login_deletes_password_prompts_on_success_and_cancel(self):
        # 1) QR login requiring 2FA: wrong password then right password -> deletes both bot prompts on success
        self.voip_client.need_2fa = True
        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:qr"))
        for _ in range(30):
            if hasattr(self.voip_client, "_pending_qr_done"):
                break
            await asyncio.sleep(0.01)
        self.voip_client._pending_qr_done.set()
        await asyncio.sleep(0.05)

        self.assertEqual(self.b._voip_login_step, "password")
        qr_pw_prompt = self.b.bot.sent[-1]
        self.assertIn("已扫码确认，请输入话务小号的两步验证密码", qr_pw_prompt.text)

        deleted_user_msgs: list[int] = []
        await self.b.on_bot_private(_private_ev(999, "wrong-pw", deleted=deleted_user_msgs, msg_id=91))
        retry_prompt = self.b.bot.sent[-1]
        self.assertIn("两步验证密码不正确", retry_prompt.text)
        self.assertNotIn(qr_pw_prompt.id, self.b.bot.deleted)

        await self.b.on_bot_private(_private_ev(999, "secret-2fa-password", deleted=deleted_user_msgs, msg_id=92))
        self.assertEqual(deleted_user_msgs, [91, 92])
        self.assertTrue(self.voip_client.authorized)
        self.assertIn(qr_pw_prompt.id, self.b.bot.deleted)
        self.assertIn(retry_prompt.id, self.b.bot.deleted)
        self.assertIn("话务桥接小号登录成功", self.b.bot.sent[-1].text)

        # 2) Cancel from retry prompt edits that message in place while deleting the earlier prompt
        self.voip_client.authorized = False
        self.voip_client.session = object()
        self.b._voip_authorized = False
        self.b.bot.deleted.clear()
        delattr(self.voip_client, "_pending_qr_done")

        await self.b.on_bot_callback(_CallbackEvent(999, b"voip:qr"))
        for _ in range(30):
            if hasattr(self.voip_client, "_pending_qr_done"):
                break
            await asyncio.sleep(0.01)
        self.voip_client._pending_qr_done.set()
        await asyncio.sleep(0.05)
        first_prompt = self.b.bot.sent[-1]

        await self.b.on_bot_private(_private_ev(999, "wrong-pw", msg_id=93))
        second_prompt = self.b.bot.sent[-1]

        cancel_cb = _CallbackEvent(999, b"voip:cancel", msg_id=second_prompt.id)
        await self.b.on_bot_callback(cancel_cb)
        self.assertIn(first_prompt.id, self.b.bot.deleted)
        self.assertNotIn(second_prompt.id, self.b.bot.deleted)
        self.assertTrue(cancel_cb.edits)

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


def _make_jpeg_bytes(width: int = 160, height: int = 120, color: tuple[int, int, int] = (30, 140, 220)) -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _callback_buttons(sent) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for row in sent.kwargs.get("buttons") or ():
        for b in row:
            data = getattr(getattr(b, "type", None), "data", None) or getattr(b, "data", None)
            if isinstance(data, (bytes, bytearray)):
                out.append((b.text, bytes(data)))
    return out


class VoipSignalingAndMediaBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.voip_client, self.ntg_mod, self.ntg, self.b = await self._make_bridge(web_app_url="")

    async def _make_bridge(self, *, web_app_url: str = "", voip_video_codec: str = "h264"):
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                web_app_url=web_app_url,
                web_app_listen="127.0.0.1:0",
                voip_video_codec=voip_video_codec,
            ),
            Path(self.tmp.name) / ("webapp.toml" if web_app_url else "config.toml"),
        )
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_thread("room1@chatroom", "Project Team", kind="group")
        self.daemon.group_members["room1@chatroom"] = [
            {"id": "wxid_alice", "displayName": "Alice"},
            {"id": "wxid_bob", "displayName": "Bob"},
        ]
        user_c = _RecordingFakeUser()
        user_c.me = SimpleNamespace(
            id=999, first_name="MainOwner", last_name="", username="main_owner", phone="15559990000"
        )

        async def _u_get_me():
            return user_c.me

        user_c.get_me = _u_get_me
        voip_c = FakeVoipClient(authorized=True, me_id=777, need_2fa=False)
        voip_c.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
        ntg_mod, ntg = make_fake_ntgcalls_module()
        b = Bridge(
            cfg,
            user_client=user_c,
            bot_client=FakeBot(),
            voip_client=voip_c,
            ntg_module=ntg_mod,
        )
        await b.wx.http.aclose()
        b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        b.wx._poll_initial_delay = 0.0
        b.wx._avatar_poll_interval = 0.0
        b._bot_pair_wait = 0.0
        b.bot_input = object()
        b.bot_me = SimpleNamespace(username="mybot", id=10)
        b.tg_ready.set()
        b.wx_ready = True
        b.owner_id = 999
        b.me = user_c.me
        await b.wx.resolve_account()
        await b.start_voip_if_authorized()
        self.assertTrue(b.voip_ready)

        self.sock = _FakeCallsSocket()
        b._calls_sock = self.sock
        self.media = _FakeMediaSocket()
        self.ready_payload = {
            "type": "media.ready",
            "protocolVersion": 4,
            "sendTracks": [
                {
                    "media": "audio",
                    "id": 1,
                    "generation": 1,
                    "direction": "send",
                    "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                },
                {
                    "media": "video",
                    "id": 65537,
                    "generation": 1,
                    "direction": "send",
                    "active": True,
                    "format": {
                        "codec": "h264" if ffmpeg_supports_libx264() else "jpeg",
                        "mode": "passthrough",
                        "maxWidth": 640,
                        "maxHeight": 480,
                        "maxFps": 15,
                        "bitrateKbps": 600,
                    },
                },
            ],
            "receiveTracks": [
                {
                    "media": "audio",
                    "id": 2,
                    "generation": 1,
                    "direction": "receive",
                    "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                },
                {
                    "media": "video",
                    "id": 65538,
                    "generation": 1,
                    "direction": "receive",
                    "participantId": "wxid_alice",
                    "active": True,
                    "format": {"codec": "jpeg", "mode": "transcoded", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                },
            ],
        }

        async def _call_media(call_id, client_id, owner_token, timeout=10.0):
            return self.media, self.ready_payload

        b.wx.call_media = _call_media
        await b.handle_call_event(
            {
                "type": "hello",
                "protocolVersion": 4,
                "clientId": "ctl-voip",
                "conferenceInvitations": [],
                "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                "capabilities": {
                    "directAudio": True,
                    "directVideo": True,
                    "conferenceAudio": True,
                    "conferenceVideo": True,
                    "conferenceJoin": True,
                    "conferenceCreate": True,
                    "conferenceInvite": True,
                },
                "videoCapabilities": {
                    "sendCodecs": ["h264", "jpeg"],
                    "receiveCodecs": ["h264", "jpeg"],
                    "maxWidth": 1280,
                    "maxHeight": 720,
                    "maxFps": 20,
                },
            }
        )
        return voip_c, ntg_mod, ntg, b

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _wait_until(self, pred, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not pred():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Condition not met within timeout")
            await asyncio.sleep(0.015)

    async def test_incoming_1v1_voice_dynamic_rename_floodwait_and_bidirectional_pcm(self):
        def _wire_pending_to_offered(call_id: str):
            async def on_cmd(cmd: dict):
                if cmd["type"] == "call.ready" and cmd.get("ready") and (cmd.get("scope") or {}).get("kind") == "offer":
                    async def _emit():
                        await asyncio.sleep(0.005)
                        await self.b.handle_call_event(
                            {
                                "type": "call.offered",
                                "offer": {
                                    "callId": call_id,
                                    "revision": 2,
                                    "kind": "direct",
                                    "callType": "voice",
                                    "callerId": "wxid_alice",
                                },
                            }
                        )
                    asyncio.create_task(_emit())
                    return {"type": "command.result", "status": "accepted"}
                if cmd["type"] == "call.answer":
                    async def _conn():
                        await asyncio.sleep(0.005)
                        await self.b.handle_call_event(
                            {
                                "type": "call.state",
                                "call": {
                                    "callId": call_id,
                                    "revision": 3,
                                    "kind": "direct",
                                    "callType": "voice",
                                    "direction": "incoming",
                                    "state": "connected",
                                    "ownedByThisClient": True,
                                },
                            }
                        )
                    asyncio.create_task(_conn())
                    return {"type": "command.result", "status": "accepted", "ownerToken": "own-v1"}
                return {"type": "command.result", "status": "accepted"}

            self.sock.on_command = on_cmd

        _wire_pending_to_offered("wx-v1")
        await self.b.handle_call_event(
            {
                "type": "call.pending",
                "offer": {
                    "callId": "wx-v1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(
            lambda: any(type(r).__name__ == "RequestCallRequest" for r in self.voip_client.requests)
        )
        # Anti-goal: WeChat call must NOT be answered while Telegram is merely ringing!
        self.assertEqual(self.sock.commands, [])
        prof_reqs = [r for r in self.voip_client.requests if type(r).__name__ == "UpdateProfileRequest"]
        self.assertEqual(len(prof_reqs), 1)
        self.assertIn("Alice", prof_reqs[0].first_name)
        req_call = next(r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest")
        self.assertFalse(req_call.video)

        # Answer on lock screen -> parallel ConfirmCallRequest + connect_p2p + WeChat call.ready + call.answer
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=9001,
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call.protocol,
                )
            )
        )
        await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))
        self.assertTrue(any(type(r).__name__ == "ConfirmCallRequest" for r in self.voip_client.requests))
        self.assertEqual(len(self.ntg.connected_p2p), 1)
        card = self.b.bot.sent[-1]
        await self._wait_until(lambda: "原生接听" in (card.text or ""))

        # Downlink: WeChat 1280B PCM (40ms @ 16kHz) -> sliced into four 320B (10ms) frames sent to MICROPHONE
        pcm_in = array.array("h", [1234] * 640).tobytes()
        await self.media.queue.put({"type": "audio.chunk", "trackId": 2, "pcm": pcm_in})
        await self._wait_until(
            lambda: len([f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.MICROPHONE]) >= 4
        )
        mic_frames = [f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.MICROPHONE]
        for idx in range(4):
            self.assertEqual(len(mic_frames[idx][2]), 320)
        self.assertGreater(
            mic_frames[3][3].absolute_capture_timestamp_ms,
            mic_frames[0][3].absolute_capture_timestamp_ms,
        )

        # Uplink: two 10ms (320B) PLAYBACK MICROPHONE frames -> coalesced into one 20ms (640B) WXCM PCM_S16LE frame
        uplink_10ms_a = array.array("h", [2345] * 160).tobytes()
        uplink_10ms_b = array.array("h", [2345] * 160).tobytes()
        self.ntg.emit_remote_frames(
            999,
            self.ntg_mod.StreamDevice.MICROPHONE,
            [
                self.ntg_mod.Frame(
                    ssrc=11,
                    data=uplink_10ms_a,
                    frame_data=self.ntg_mod.FrameData(1000, self.ntg_mod.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                ),
                self.ntg_mod.Frame(
                    ssrc=11,
                    data=uplink_10ms_b,
                    frame_data=self.ntg_mod.FrameData(1010, self.ntg_mod.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                ),
            ],
        )
        await self._wait_until(lambda: len(self.media.sent_bytes) >= 1)
        wxcm = decode_wxcm_frame(self.media.sent_bytes[0])
        self.assertIsNotNone(wxcm)
        assert wxcm is not None
        self.assertEqual(wxcm["kind"], WXCM_KIND_PCM_S16LE)
        self.assertEqual(wxcm["payload"], uplink_10ms_a + uplink_10ms_b)

        # Remote mic mute/unmute sync -> call.mute
        self.ntg.emit_remote_source(999, self.ntg_mod.StreamDevice.MICROPHONE, self.ntg_mod.StreamStatus.PAUSED)
        await self._wait_until(
            lambda: any(c.get("type") == "call.mute" and c.get("muted") is True for c in self.sock.commands)
        )
        self.ntg.emit_remote_source(999, self.ntg_mod.StreamDevice.MICROPHONE, self.ntg_mod.StreamStatus.ACTIVE)
        await self._wait_until(
            lambda: any(c.get("type") == "call.mute" and c.get("muted") is False for c in self.sock.commands)
        )

        # Hangup via chat card [📴 挂断] button -> call.hangup + DiscardCallRequest + call.ready(False)
        hup_data = next(d for label, d in _callback_buttons(card) if d.startswith(b"callhup:"))
        await self.b.on_bot_callback(_CallbackEvent(999, hup_data, chat_id=card.chat, msg_id=card.id))
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "wx-v1",
                    "revision": 4,
                    "kind": "direct",
                    "callType": "voice",
                    "direction": "incoming",
                    "state": "ended",
                    "ownedByThisClient": False,
                },
            }
        )
        await self._wait_until(lambda: not self.b.has_voip_session("wx-v1"))
        self.assertTrue(any(c.get("type") == "call.hangup" for c in self.sock.commands))
        self.assertTrue(any(type(r).__name__ == "DiscardCallRequest" for r in self.voip_client.requests))
        self.assertTrue(any(c.get("type") == "call.ready" and c.get("ready") is False for c in self.sock.commands))

        # FloodWaitError on dynamic rename must NEVER block a subsequent incoming call ring!
        self.voip_client.profile_flood_seconds = 120
        self.b._last_voip_profile_at = -1e9
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "wx-v2",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_bob",
                },
            }
        )
        await self._wait_until(
            lambda: len([r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"]) == 2
        )

    async def test_incoming_1v1_video_bidirectional_frames_and_camera_toggle(self):
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                async def _conn():
                    await asyncio.sleep(0.005)
                    await self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "wx-vid1",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "video",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                asyncio.create_task(_conn())
                return {"type": "command.result", "status": "accepted", "ownerToken": "own-vid1"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "wx-vid1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "video",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(
            lambda: any(type(r).__name__ == "RequestCallRequest" for r in self.voip_client.requests)
        )
        req_call = next(r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest")
        self.assertTrue(req_call.video)
        cap_desc = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))]
        play_desc = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.PLAYBACK))]
        self.assertIsNotNone(cap_desc.camera)
        self.assertIsNotNone(play_desc.camera)

        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=9001,
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call.protocol,
                )
            )
        )
        await self._wait_until(
            lambda: len([s for s in self.media.sent if s.get("type") == "track.start"]) >= 2
        )
        ans_cmd = next(c for c in self.sock.commands if c["type"] == "call.answer")
        self.assertTrue(ans_cmd.get("cameraEnabled"))
        ready_cmd = next(c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready"))
        self.assertIn("video", ready_cmd)

        # Downlink video: WeChat JPEG frame -> decoded I420 sent to ntg CAMERA
        jpg = _make_jpeg_bytes(160, 120)
        await self.media.queue.put(
            {
                "type": "video.frame",
                "trackId": 65538,
                "kind": WXCM_KIND_JPEG,
                "flags": 0,
                "timestampMicros": 100_000,
                "payload": jpg,
            }
        )
        await self._wait_until(
            lambda: any(f[1] == self.ntg_mod.StreamDevice.CAMERA for f in self.ntg.external_frames),
            timeout=3.0,
        )

        # Uplink video: ntg CAMERA I420 frame (rotation=90) -> encoded WXCM video frame on media socket
        src_i420 = _make_i420_quadrant_frame(160, 120)
        for idx in range(3):
            self.ntg.emit_remote_frames(
                999,
                self.ntg_mod.StreamDevice.CAMERA,
                [
                    self.ntg_mod.Frame(
                        ssrc=22,
                        data=src_i420,
                        frame_data=self.ntg_mod.FrameData(
                            1000 + idx * 50, self.ntg_mod.VideoRotation.VIDEO_ROTATION_90, 160, 120
                        ),
                    )
                ],
            )
            await asyncio.sleep(0.05)
        await self._wait_until(
            lambda: any(
                (decode_wxcm_frame(b) or {}).get("kind") in (WXCM_KIND_H264, WXCM_KIND_JPEG)
                for b in self.media.sent_bytes
            ),
            timeout=3.0,
        )
        vid_wxcm = next(
            decode_wxcm_frame(b)
            for b in self.media.sent_bytes
            if (decode_wxcm_frame(b) or {}).get("kind") in (WXCM_KIND_H264, WXCM_KIND_JPEG)
        )
        assert vid_wxcm is not None
        if vid_wxcm["kind"] == WXCM_KIND_H264:
            self.assertEqual(vid_wxcm["flags"] & 0x0C, 0x04)

        # Remote camera pause/resume -> call.camera
        self.ntg.emit_remote_source(999, self.ntg_mod.StreamDevice.CAMERA, self.ntg_mod.StreamStatus.PAUSED)
        await self._wait_until(
            lambda: any(c.get("type") == "call.camera" and c.get("enabled") is False for c in self.sock.commands)
        )
        self.ntg.emit_remote_source(999, self.ntg_mod.StreamDevice.CAMERA, self.ntg_mod.StreamStatus.ACTIVE)
        await self._wait_until(
            lambda: any(c.get("type") == "call.camera" and c.get("enabled") is True for c in self.sock.commands)
        )

        # Remote WeChat peer turning off camera pauses downlink CAMERA pushes
        await self.b.handle_call_event(
            {
                "type": "call.control",
                "callId": "wx-vid1",
                "participantId": "wxid_alice",
                "control": {"kind": "camera", "enabled": False},
            }
        )
        cam_count_before = len([f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.CAMERA])
        await self.media.queue.put(
            {
                "type": "video.frame",
                "trackId": 65538,
                "kind": WXCM_KIND_JPEG,
                "flags": 0,
                "timestampMicros": 200_000,
                "payload": jpg,
            }
        )
        await asyncio.sleep(0.05)
        self.assertEqual(
            len([f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.CAMERA]),
            cam_count_before,
        )

    async def test_lock_screen_decline_peer_cancel_and_answered_on_wechat_mobile(self):
        # 1) Lock-screen decline on pending 1v1 offer -> scoped call.ready + call.reject
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                async def _offer():
                    await asyncio.sleep(0.005)
                    await self.b.handle_call_event(
                        {
                            "type": "call.offered",
                            "offer": {
                                "callId": "c-dec",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "voice",
                                "callerId": "wxid_alice",
                            },
                        }
                    )
                asyncio.create_task(_offer())
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.pending",
                "offer": {
                    "callId": "c-dec",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(
            lambda: any(type(r).__name__ == "RequestCallRequest" for r in self.voip_client.requests)
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(
                    id=9001,
                    reason=types.PhoneCallDiscardReasonBusy(),
                )
            )
        )
        await self._wait_until(lambda: any(c.get("type") == "call.reject" for c in self.sock.commands))
        self.assertIn("已在 Telegram 拒接", self.b.bot.sent[-1].text)

        # 2) WeChat peer cancels before answer -> DiscardCallRequest stops Telegram ring
        self.sock.on_command = None
        await self.b.handle_call_event(
            {
                "type": "call.pending",
                "offer": {
                    "callId": "c-wx-cancel",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_bob",
                },
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        discards_before = len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"])
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        await self._wait_until(
            lambda: len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"])
            > discards_before
        )
        self.assertIsNone(self.b._active_voip_call)

        # 3) User answers on mobile WeChat app -> call.state(connected, ownedByThisClient=False) stops Telegram ring
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "c-wx-mobile",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_bob",
                },
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        discards_before = len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"])
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "c-wx-mobile",
                    "revision": 2,
                    "kind": "direct",
                    "callType": "voice",
                    "direction": "incoming",
                    "state": "connected",
                    "ownedByThisClient": False,
                },
            }
        )
        await self._wait_until(
            lambda: len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"])
            > discards_before
        )
        self.assertIsNone(self.b._active_voip_call)

    async def test_group_voice_invitation_multitrack_mixing_and_group_video_skips_voip(self):
        # 1) Group VIDEO invitation skips native VoIP ring ONLY when voip_video_codec == "off"
        self.b.cfg.bridge.voip_video_codec = "off"
        try:
            await self.b.handle_call_event(
                {
                    "type": "conference.invitations",
                    "invitations": [
                        {
                            "invitationId": "inv-vid",
                            "revision": 1,
                            "callType": "video",
                            "groupId": "room1@chatroom",
                            "callerId": "wxid_alice",
                        }
                    ],
                }
            )
            await asyncio.sleep(0.03)
            self.assertEqual([r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"], [])
            await self.b.handle_call_event({"type": "conference.invitations", "invitations": []})
        finally:
            self.b.cfg.bridge.voip_video_codec = "h264"

        # 2) Group VOICE invitation rings natively; lock-screen decline stops ring without calling call.reject
        await self.b.handle_call_event(
            {
                "type": "conference.invitations",
                "invitations": [
                    {
                        "invitationId": "inv-voice-1",
                        "revision": 1,
                        "callType": "voice",
                        "groupId": "room1@chatroom",
                        "callerId": "wxid_alice",
                    }
                ],
            }
        )
        await self._wait_until(
            lambda: len([r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"]) == 1
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=9001, reason=types.PhoneCallDiscardReasonBusy())
            )
        )
        await asyncio.sleep(0.03)
        self.assertFalse(any(c.get("type") == "call.reject" for c in self.sock.commands))

        # 3) Group VOICE invitation answered -> call.join(cameraEnabled=False) + multi-track PCM mixing
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.join":
                async def _conn():
                    await asyncio.sleep(0.005)
                    await self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "conf-c1",
                                "revision": 2,
                                "kind": "conference",
                                "callType": "voice",
                                "groupId": "room1@chatroom",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                asyncio.create_task(_conn())
                return {"type": "command.result", "status": "accepted", "callId": "conf-c1", "ownerToken": "own-conf"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "conference.invitations",
                "invitations": [
                    {
                        "invitationId": "inv-voice-2",
                        "revision": 2,
                        "callType": "",
                        "groupId": "room1@chatroom",
                        "callerId": "wxid_bob",
                    }
                ],
            }
        )
        await self._wait_until(
            lambda: len([r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"]) == 2
        )
        req_call = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=9002,
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call.protocol,
                )
            )
        )
        await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))
        join_cmd = next(c for c in self.sock.commands if c["type"] == "call.join")
        self.assertIs(join_cmd.get("cameraEnabled"), False)

        # Feed 100ms (5 x 20ms) on two tracks (12000 + 15000 = 27000 -> soft-clipped > 16384 and < 27000)
        t1 = array.array("h", [12000] * (320 * 5)).tobytes()
        t2 = array.array("h", [15000] * (320 * 5)).tobytes()
        await self.media.queue.put({"type": "audio.chunk", "trackId": 11, "pcm": t1})
        await self.media.queue.put({"type": "audio.chunk", "trackId": 22, "pcm": t2})
        await self._wait_until(
            lambda: any(
                f[1] == self.ntg_mod.StreamDevice.MICROPHONE and pcm_peak(f[2]) > 16384
                for f in self.ntg.external_frames
            )
        )
        loud = next(
            f[2]
            for f in self.ntg.external_frames
            if f[1] == self.ntg_mod.StreamDevice.MICROPHONE and pcm_peak(f[2]) > 16384
        )
        self.assertLess(pcm_peak(loud), 27000)

    async def test_webapp_and_voip_coexistence_claimed_by_arbitration_and_second_call_busy_fallback(self):
        voip_c, ntg_mod, ntg, bw = await self._make_bridge(web_app_url="http://127.0.0.1/wxcall")
        try:
            async def on_cmd(cmd: dict):
                if cmd["type"] == "call.answer":
                    return {"type": "command.result", "status": "accepted", "ownerToken": f"tok-{cmd['callId']}"}
                return {"type": "command.result", "status": "accepted"}

            self.sock.on_command = on_cmd

            # Order 1: WebApp answers first -> immediately discards VoIP ring
            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "co-1",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            await self._wait_until(lambda: (bw._active_voip_call or {}).get("tg_call_id") is not None)
            card1 = bw.bot.sent[-1]
            self.assertEqual(len(_button_urls(card1)), 0)
            entry1 = bw._active_calls["co-1"]
            await bw.web_app.answer(entry1, None)
            self.assertEqual(entry1.get("claimed_by"), "webapp")
            await self._wait_until(lambda: bw._active_voip_call is None)
            self.assertTrue(any(type(r).__name__ == "DiscardCallRequest" for r in voip_c.requests))
            await bw.web_app.sessions["co-1"].close()

            # Order 2: VoIP answers first -> WebApp cannot answer and shows native-answered state;
            # 2nd concurrent incoming call falls back to chat card without interrupting active VoIP call
            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "co-2",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            await self._wait_until(lambda: (bw._active_voip_call or {}).get("tg_call_id") is not None)
            entry2 = bw._active_calls["co-2"]
            tok2 = bw.web_app.token_for_call(entry2)
            req_call2 = [r for r in voip_c.requests if type(r).__name__ == "RequestCallRequest"][-1]
            await voip_c.fire_raw(
                types.UpdatePhoneCall(
                    phone_call=types.PhoneCallAccepted(
                        id=bw._active_voip_call["tg_call_id"],
                        access_hash=888000111,
                        date=1700000000,
                        admin_id=777,
                        participant_id=999,
                        g_b=b"\xcc" * 256,
                        protocol=req_call2.protocol,
                    )
                )
            )
            await self._wait_until(lambda: entry2.get("claimed_by") == "voip" and bw.has_voip_session("co-2"))
            from bridge.webapp.calls import CallActionError

            with self.assertRaises(CallActionError) as err_ctx:
                await bw.web_app.answer(entry2, None)
            self.assertIn("原生通话", str(err_ctx.exception))
            st2 = bw.web_app._state(tok2, None)
            self.assertFalse(st2["answerable"])
            self.assertIn("原生通话", st2["status"])

            # Concurrent 2nd incoming WeChat call while co-2 is active on VoIP -> chat card only, no 3rd RequestCall
            reqs_before = len([r for r in voip_c.requests if type(r).__name__ == "RequestCallRequest"])
            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "co-busy",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_bob",
                    },
                }
            )
            await asyncio.sleep(0.03)
            self.assertEqual(
                len([r for r in voip_c.requests if type(r).__name__ == "RequestCallRequest"]),
                reqs_before,
            )
            self.assertEqual(bw._active_voip_call["wx_call_id"], "co-2")
            self.assertIn("Bob", bw.bot.sent[-1].text)
        finally:
            await bw.close()
            bw.store.db.close()

    async def test_voip_ready_hides_webapp_buttons_on_dial_and_incoming_and_restores_when_paused(self):
        voip_c, ntg_mod, ntg, bw = await self._make_bridge(web_app_url="http://127.0.0.1/wxcall")
        try:
            self.assertTrue(bw.voip_ready)
            self.assertIsNotNone(bw.web_app)
            bw.store.link("wxid_alice", -701, "Alice")
            bw.store.link("room1@chatroom", -702, "Project Team")

            # 1) 1v1 /call -> only native voice/video buttons + cancel, no web URL buttons
            await bw.on_tg_message(tg_event(-701, 10, "/call"))
            dial_card = bw.bot.sent[-1]
            self.assertEqual(_button_urls(dial_card), [])
            self.assertEqual(
                [label for label, _ in _callback_buttons(dial_card)],
                ["📞 原生语音呼叫", "📹 原生视频呼叫", "✖️ 取消"],
            )
            self.assertIn("话务小号", dial_card.text)
            self.assertNotIn("通话页面", dial_card.text)

            # 2) Group /call after selecting a member -> native group voice + native group video buttons, no web URL buttons
            await bw.on_tg_message(tg_event(-702, 11, "/call"))
            gcard = bw.bot.sent[-1]
            pick_t0 = next(d for _, d in _callback_buttons(gcard) if d.startswith(b"dialp:") and d.endswith(b":t0"))
            await bw.on_bot_callback(_CallbackEvent(999, pick_t0, chat_id=-702, msg_id=gcard.id))
            self.assertEqual(_button_urls(gcard), [])
            glabels = [label for label, _ in _callback_buttons(gcard)]
            self.assertIn("📞 原生群语音呼叫（1 人）", glabels)
            self.assertIn("📹 原生群视频呼叫（1 人）", glabels)

            # 3) Incoming 1v1 voice & video offers -> no buttons at all (native call handles answer/decline)
            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "nv-in-voice",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            voice_in_card = bw.bot.sent[-1]
            self.assertEqual(_button_urls(voice_in_card), [])
            self.assertEqual(_callback_buttons(voice_in_card), [])
            await bw.handle_call_event(
                {
                    "type": "call.state",
                    "call": {
                        "callId": "nv-in-voice",
                        "revision": 2,
                        "kind": "direct",
                        "callType": "voice",
                        "direction": "incoming",
                        "state": "ended",
                    },
                }
            )
            await self._wait_until(lambda: bw._active_voip_call is None)

            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "nv-in-video",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "video",
                        "callerId": "wxid_alice",
                    },
                }
            )
            video_in_card = bw.bot.sent[-1]
            self.assertEqual(_button_urls(video_in_card), [])
            self.assertEqual(_callback_buttons(video_in_card), [])
            await bw.handle_call_event(
                {
                    "type": "call.state",
                    "call": {
                        "callId": "nv-in-video",
                        "revision": 2,
                        "kind": "direct",
                        "callType": "video",
                        "direction": "incoming",
                        "state": "ended",
                    },
                }
            )
            await self._wait_until(lambda: bw._active_voip_call is None)

            # 4) Group call invitation -> no web URL join button when VoIP is ready
            await bw.handle_call_event(
                {
                    "type": "conference.invitations",
                    "invitations": [
                        {
                            "invitationId": "inv-nv-1",
                            "revision": 1,
                            "callType": "voice",
                            "groupId": "room1@chatroom",
                            "callerId": "wxid_alice",
                        }
                    ],
                }
            )
            inv_card = bw.bot.sent[-1]
            self.assertEqual(_button_urls(inv_card), [])
            await bw.handle_call_event({"type": "conference.invitations", "invitations": []})
            await self._wait_until(lambda: bw._active_voip_call is None)

            # 5) Pausing VoIP (voip_ready=False) restores web buttons for dial, incoming, and group invite
            bw.store.set("voip_enabled", "0")
            self.assertFalse(bw.voip_ready)

            await bw.on_tg_message(tg_event(-701, 12, "/call"))
            dial_web = bw.bot.sent[-1]
            self.assertEqual(len(_button_urls(dial_web)), 2)
            self.assertEqual([label for label, _ in _callback_buttons(dial_web)], ["✖️ 取消"])
            self.assertIn("通话页面", dial_web.text)

            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "web-in-voice",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            web_in_card = bw.bot.sent[-1]
            self.assertEqual(len(_button_urls(web_in_card)), 1)
            self.assertEqual([label for label, _ in _callback_buttons(web_in_card)], ["📵 拒接"])

            await bw.handle_call_event(
                {
                    "type": "conference.invitations",
                    "invitations": [
                        {
                            "invitationId": "inv-web-1",
                            "revision": 1,
                            "callType": "voice",
                            "groupId": "room1@chatroom",
                            "callerId": "wxid_alice",
                        }
                    ],
                }
            )
            inv_web_card = bw.bot.sent[-1]
            self.assertEqual(len(_button_urls(inv_web_card)), 1)
        finally:
            await bw.close()
            bw.store.db.close()

    async def test_outgoing_call_without_webapp_1v1_and_group_ringback_to_live_media_and_record_merge(self):
        self.assertIsNone(self.b.web_app)
        self.b.store.link("wxid_alice", -701, "Alice")
        self.b.store.link("room1@chatroom", -702, "Project Team")

        # 1) 1v1 /call -> decline callback-ring cancels dial without calling WeChat
        await self.b.on_tg_message(tg_event(-701, 10, "/call"))
        dial_card1 = self.b.bot.sent[-1]
        cb_btns1 = _callback_buttons(dial_card1)
        self.assertTrue(any(d.startswith(b"voipd:") and d.endswith(b":voice") for _, d in cb_btns1))
        self.assertTrue(any(d.startswith(b"voipd:") and d.endswith(b":video") for _, d in cb_btns1))
        voice_cb1 = next(d for _, d in cb_btns1 if d.startswith(b"voipd:") and d.endswith(b":voice"))
        await self.b.on_bot_callback(_CallbackEvent(999, voice_cb1, chat_id=-701, msg_id=dial_card1.id))
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=9001, reason=types.PhoneCallDiscardReasonBusy())
            )
        )
        await asyncio.sleep(0.03)
        self.assertFalse(any(c.get("type") == "call.dial" for c in self.sock.commands))

        # 2) 1v1 /call -> answer callback-ring -> call.dial -> ringback tone -> connected media -> hangup -> type-50 merge
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.dial":
                if (cmd.get("target") or {}).get("kind") == "conference":
                    return {"type": "command.result", "status": "accepted", "callId": "out-conf-1", "ownerToken": "ot-c1"}
                return {"type": "command.result", "status": "accepted", "callId": "out-1", "ownerToken": "ot-1"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.on_tg_message(tg_event(-701, 11, "/call"))
        dial_card2 = self.b.bot.sent[-1]
        voice_cb2 = next(
            d for _, d in _callback_buttons(dial_card2) if d.startswith(b"voipd:") and d.endswith(b":voice")
        )
        await self.b.on_bot_callback(_CallbackEvent(999, voice_cb2, chat_id=-701, msg_id=dial_card2.id))
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        req_call2 = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call2.protocol,
                )
            )
        )
        await self._wait_until(lambda: any(c.get("type") == "call.dial" for c in self.sock.commands))
        # Ringback tone plays non-silent 640B PCM frames while stage == "dialing"
        await self._wait_until(
            lambda: any(
                f[1] == self.ntg_mod.StreamDevice.MICROPHONE and pcm_peak(f[2]) > 500
                for f in self.ntg.external_frames
            )
        )

        # Peer answers -> stage becomes "connected" -> switches to wx.call_media()
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "out-1",
                    "revision": 2,
                    "kind": "direct",
                    "callType": "voice",
                    "direction": "outgoing",
                    "state": "connected",
                    "ownedByThisClient": True,
                },
            }
        )
        await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))

        # Hangup from Telegram native call screen -> call.hangup -> reposted via user & absorbs type-50 record
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=9002, reason=types.PhoneCallDiscardReasonHangup())
            )
        )
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "out-1",
                    "revision": 3,
                    "kind": "direct",
                    "callType": "voice",
                    "direction": "outgoing",
                    "state": "ended",
                    "ownedByThisClient": False,
                },
            }
        )
        self.assertTrue(any(c.get("type") == "call.hangup" for c in self.sock.commands))
        bot_count_before = len(self.b.bot.sent)
        user_count_before = len(self.b.user.sent)
        self.daemon.add_message(
            "m-out-50",
            "wxid_alice",
            "[Voice Call]",
            type_=50,
            direction="outgoing",
            sender="wxid_demo_self",
            server="9901",
            summary={"kind": "call", "media": "voice", "outcome": "ended", "durationSeconds": 12},
        )
        await self.b.handle_event(
            {
                "cursor": "88",
                "kind": "message.committed",
                "data": {"messageId": "m-out-50", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
            }
        )
        self.assertEqual(len(self.b.bot.sent), bot_count_before)
        self.assertEqual(len(self.b.user.sent), user_count_before)

        # 3) Group /call without WEB_APP_URL -> pick member -> native group voice dial -> [➕ 邀请更多人] available
        self.media = _FakeMediaSocket()
        await self.b.on_tg_message(tg_event(-702, 20, "/call"))
        gcard = self.b.bot.sent[-1]
        pick_t0 = next(d for _, d in _callback_buttons(gcard) if d.startswith(b"dialp:") and d.endswith(b":t0"))
        await self.b.on_bot_callback(_CallbackEvent(999, pick_t0, chat_id=-702, msg_id=gcard.id))
        gbtns = _callback_buttons(gcard)
        self.assertTrue(any(d.startswith(b"voipd:") and d.endswith(b":voice") for _, d in gbtns))
        self.assertTrue(any(d.startswith(b"voipd:") and d.endswith(b":video") for _, d in gbtns))
        g_voip_cb = next(d for _, d in gbtns if d.startswith(b"voipd:") and d.endswith(b":voice"))
        await self.b.on_bot_callback(_CallbackEvent(999, g_voip_cb, chat_id=-702, msg_id=gcard.id))
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        req_call3 = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call3.protocol,
                )
            )
        )
        await self._wait_until(
            lambda: any(
                c.get("type") == "call.dial" and (c.get("target") or {}).get("kind") == "conference"
                for c in self.sock.commands
            )
        )
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "out-conf-1",
                    "revision": 2,
                    "kind": "conference",
                    "callType": "voice",
                    "groupId": "room1@chatroom",
                    "direction": "outgoing",
                    "state": "connected",
                    "ownedByThisClient": True,
                },
            }
        )
        await self._wait_until(
            lambda: any(d.startswith(b"callinv:") for _, d in _callback_buttons(gcard))
        )

    async def test_reverse_incoming_call_from_owner_vs_stranger(self):
        proto = types.PhoneCallProtocol(
            min_layer=92, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["8.0.0"]
        )
        # 1) Stranger calling voip_user -> immediately discarded with Busy
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=5001,
                    access_hash=111,
                    date=1700000000,
                    admin_id=12345,
                    participant_id=777,
                    g_a_hash=b"\x11" * 32,
                    protocol=proto,
                )
            )
        )
        disc1 = [r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"][-1]
        self.assertIsInstance(disc1.reason, types.PhoneCallDiscardReasonBusy)

        # 2) Owner calling voip_user when idle -> Hangup + polite /call hint
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=5002,
                    access_hash=222,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x22" * 32,
                    protocol=proto,
                )
            )
        )
        disc2 = [r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"][-1]
        self.assertIsInstance(disc2.reason, types.PhoneCallDiscardReasonHangup)
        self.assertTrue(any("/call" in (m.text or "") for m in self.b.bot.sent))

        # 3) Owner calling voip_user while a pending /call dial request exists -> ReceivedCall + AcceptCall -> PhoneCall bridges it
        self.b.store.link("wxid_alice", -705, "Alice")
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.dial":
                return {"type": "command.result", "status": "accepted", "callId": "rev-out-1", "ownerToken": "ot-rev"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.on_tg_message(tg_event(-705, 30, "/call"))
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=5003,
                    access_hash=333,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x33" * 32,
                    protocol=proto,
                )
            )
        )
        self.assertTrue(any(type(r).__name__ == "ReceivedCallRequest" for r in self.voip_client.requests))
        self.assertTrue(any(type(r).__name__ == "AcceptCallRequest" for r in self.voip_client.requests))

        conn = types.PhoneConnectionWebrtc(
            id=1, ip="149.154.167.91", ipv6="", port=32000, username="u", password="p", turn=True, stun=True
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCall(
                    id=5003,
                    access_hash=333,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_or_b=b"\xee" * 256,
                    key_fingerprint=987654321,
                    protocol=proto,
                    connections=[conn],
                    start_date=1700000001,
                    p2p_allowed=True,
                )
            )
        )
        await self._wait_until(lambda: any(c.get("type") == "call.dial" for c in self.sock.commands))
        self.assertGreaterEqual(len(self.ntg.connected_p2p), 1)

    async def test_native_group_video_invite_multitrack_grid_watch_cap_and_camera_off(self):
        from PIL import Image
        import io
        from bridge.voip_media import parse_annexb_sps_size

        # Even if user configured 1080p@24fps and host advertises 1920x1080@24, conference call.ready MUST cap at 640x480@15
        self.b.cfg.bridge.voip_video_quality = "1080p"
        self.b._calls_video_caps = {"maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}

        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                        },
                        {
                            "media": "video",
                            "id": 65537,
                            "generation": 1,
                            "direction": "send",
                            "active": True,
                            "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                        },
                    ],
                    "receiveTracks": [
                        {"media": "video", "id": 501, "direction": "receive", "participantId": "p1", "active": True, "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480}},
                        {"media": "video", "id": 502, "direction": "receive", "participantId": "p2", "active": True, "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480}},
                        {"media": "video", "id": 503, "direction": "receive", "participantId": "p3", "active": True, "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480}},
                        {"media": "video", "id": 504, "direction": "receive", "participantId": "p4", "active": True, "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480}},
                        {"media": "video", "id": 505, "direction": "receive", "participantId": "p5", "active": True, "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480}},
                    ],
                },
            ),
        )

        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.join":
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "conf-vid-1",
                                "revision": 2,
                                "kind": "conference",
                                "callType": "video",
                                "groupId": "room1@chatroom",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                                "participants": [
                                    {"participantId": "p1", "contactId": "wxid_alice", "membership": "joined", "cameraEnabled": True},
                                    {"participantId": "p2", "contactId": "wxid_bob", "membership": "joined", "cameraEnabled": True},
                                    {"participantId": "p3", "contactId": "wxid_c", "membership": "joined", "cameraEnabled": True},
                                    {"participantId": "p4", "contactId": "wxid_d", "membership": "joined", "cameraEnabled": True},
                                    {"participantId": "p5", "contactId": "wxid_e", "membership": "joined", "cameraEnabled": True},
                                ],
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "callId": "conf-vid-1", "ownerToken": "ot-cv1"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "conference.invitations",
                "invitations": [
                    {
                        "invitationId": "inv-gvid-1",
                        "revision": 1,
                        "callType": "video",
                        "groupId": "room1@chatroom",
                        "callerId": "wxid_alice",
                    }
                ],
            }
        )
        await self._wait_until(
            lambda: any(type(r).__name__ == "RequestCallRequest" for r in self.voip_client.requests)
        )
        req_call = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        self.assertTrue(req_call.video)
        prof = [r for r in self.voip_client.requests if type(r).__name__ == "UpdateProfileRequest"][-1]
        self.assertIn("📹", prof.first_name)
        self.assertIn("Project Team", prof.first_name)

        # Follow-up conference.invitations refresh with callType="video" MUST NOT tear down the ringing VoIP call
        await self.b.handle_call_event(
            {
                "type": "conference.invitations",
                "invitations": [
                    {
                        "invitationId": "inv-gvid-1",
                        "revision": 2,
                        "callType": "video",
                        "groupId": "room1@chatroom",
                        "callerId": "wxid_alice",
                    }
                ],
            }
        )
        self.assertIsNotNone(self.b._active_voip_call)

        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_call.protocol,
                )
            )
        )
        await self._wait_until(
            lambda: len([s for s in self.media.sent if s.get("type") == "track.start"]) >= 2
        )
        ready_cmd = next(c for c in self.sock.commands if c["type"] == "call.ready" and c.get("ready"))
        self.assertEqual(
            (ready_cmd["video"]["maxWidth"], ready_cmd["video"]["maxHeight"], ready_cmd["video"]["maxFps"]),
            (640, 480, 15),
        )
        join_cmd = next(c for c in self.sock.commands if c["type"] == "call.join")
        self.assertIs(join_cmd.get("cameraEnabled"), True)

        # 5th video track (505) exceeds 4-tile cap -> automatically unwatched via call.watch(trackId=505, enabled=False)
        await self._wait_until(
            lambda: any(
                c.get("type") == "call.watch" and c.get("trackId") == 505 and c.get("enabled") is False
                for c in self.sock.commands
            )
        )

        # 1) Only Alice (track 501) sends a 160x120 video frame -> 1-up native 160x120 passthrough
        self.ntg.external_frames.clear()
        await self.media.queue.put(
            {
                "type": "video.frame",
                "trackId": 501,
                "kind": WXCM_KIND_JPEG,
                "flags": 0,
                "payload": _make_jpeg_bytes(160, 120, color=(225, 225, 225)),
            }
        )
        await self._wait_until(
            lambda: any(f[1] == self.ntg_mod.StreamDevice.CAMERA for f in self.ntg.external_frames)
        )
        cam1 = [f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.CAMERA][-1]
        self.assertEqual((cam1[3].width, cam1[3].height), (160, 120))

        # 2) Bob (track 502) also sends a 160x120 frame -> transitions to 2-up vertical split composite!
        self.ntg.external_frames.clear()
        await self.media.queue.put(
            {
                "type": "video.frame",
                "trackId": 502,
                "kind": WXCM_KIND_JPEG,
                "flags": 0,
                "payload": _make_jpeg_bytes(160, 120, color=(85, 85, 85)),
            }
        )
        await self._wait_until(
            lambda: any(
                f[1] == self.ntg_mod.StreamDevice.CAMERA and f[3].height > 120
                for f in self.ntg.external_frames
            )
        )
        cam2 = [f for f in self.ntg.external_frames if f[1] == self.ntg_mod.StreamDevice.CAMERA][-1]
        gw, gh = cam2[3].width, cam2[3].height
        self.assertGreater(gh, gw)
        self.assertGreater(cam2[2][(gh // 4) * gw + (gw // 2)], 180)
        self.assertLess(cam2[2][(gh * 3 // 4) * gw + (gw // 2)], 130)

        # 3) Bob (p2) turns off camera via call.control -> MUST NOT blind Alice's video (entry["remote_camera"] bug),
        # immediately snaps back to Alice's 1-up 160x120 AND promotes track 505 to watched!
        self.ntg.external_frames.clear()
        await self.b.handle_call_event(
            {
                "type": "call.control",
                "callId": "conf-vid-1",
                "participantId": "p2",
                "control": {"kind": "camera", "enabled": False},
            }
        )
        await self._wait_until(
            lambda: any(
                c.get("type") == "call.watch" and c.get("trackId") == 505 and c.get("enabled") is True
                for c in self.sock.commands
            )
        )
        self.assertIsNotNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera)
        await self._wait_until(
            lambda: any(
                f[1] == self.ntg_mod.StreamDevice.CAMERA and (f[3].width, f[3].height) == (160, 120)
                for f in self.ntg.external_frames
            )
        )

        # 4) Uplink 960x720 camera frame from Telegram in a conference call is clamped to <= 640x480
        self.media.sent_bytes.clear()
        big_cam = _make_i420_quadrant_frame(960, 720)
        for idx in range(2):
            self.ntg.emit_remote_frames(
                999,
                self.ntg_mod.StreamDevice.CAMERA,
                [
                    self.ntg_mod.Frame(
                        ssrc=77,
                        data=big_cam,
                        frame_data=self.ntg_mod.FrameData(
                            3000 + idx * 80,
                            self.ntg_mod.VideoRotation.VIDEO_ROTATION_0,
                            960,
                            720,
                        ),
                    )
                ],
            )
            await asyncio.sleep(0.08)
        await self._wait_until(lambda: len(self.media.sent_bytes) >= 1, timeout=3.0)
        tx_pkt = decode_wxcm_frame(self.media.sent_bytes[0])
        assert tx_pkt is not None
        if tx_pkt["kind"] == WXCM_KIND_JPEG:
            with Image.open(io.BytesIO(tx_pkt["payload"])) as im:
                self.assertLessEqual(max(im.size), 640)
                self.assertLessEqual(min(im.size), 480)
        else:
            sps_sz = parse_annexb_sps_size(WXCM_KIND_H264, tx_pkt["payload"])
            assert sps_sz is not None
            self.assertLessEqual(max(sps_sz), 640)
            self.assertLessEqual(min(sps_sz), 480)

        # 5) Remaining remote peers disable cameras -> CAPTURE.camera turns off cleanly (no frozen frame)
        for pid in ("p1", "p3", "p4", "p5"):
            await self.b.handle_call_event(
                {
                    "type": "call.control",
                    "callId": "conf-vid-1",
                    "participantId": pid,
                    "control": {"kind": "camera", "enabled": False},
                }
            )
        await self._wait_until(
            lambda: self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera is None
        )

    async def test_native_group_video_dial_midcall_voice_upgrade_and_reverse_call(self):
        self.b.store.link("room1@chatroom", -730, "Project Team")
        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                        },
                        {
                            "media": "video",
                            "id": 65537,
                            "generation": 1,
                            "direction": "send",
                            "active": True,
                            "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                        },
                    ],
                    "receiveTracks": [],
                },
            ),
        )

        call_seq = 0

        async def on_cmd(cmd: dict):
            nonlocal call_seq
            if cmd["type"] in ("call.dial", "call.join"):
                call_seq += 1
                cid = f"gvid-seq-{call_seq}"
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": cid,
                                "revision": 2,
                                "kind": "conference",
                                "callType": cmd.get("callType") or ("video" if cmd.get("cameraEnabled") else "voice"),
                                "groupId": "room1@chatroom",
                                "direction": "outgoing" if cmd["type"] == "call.dial" else "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "callId": cid, "ownerToken": f"ot-{cid}"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd

        # 1) Outgoing group /call -> press [📹 原生群视频呼叫（1 人）] -> video callback ring -> call.dial(video, cameraEnabled=True)
        await self.b.on_tg_message(tg_event(-730, 81, "/call"))
        gcard = self.b.bot.sent[-1]
        pick_t0 = next(d for _, d in _callback_buttons(gcard) if d.startswith(b"dialp:") and d.endswith(b":t0"))
        await self.b.on_bot_callback(_CallbackEvent(999, pick_t0, chat_id=-730, msg_id=gcard.id))
        vid_cb = next(d for _, d in _callback_buttons(gcard) if d.startswith(b"voipd:") and d.endswith(b":video"))
        await self.b.on_bot_callback(_CallbackEvent(999, vid_cb, chat_id=-730, msg_id=gcard.id))
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        req_c1 = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        self.assertTrue(req_c1.video)
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c1.protocol,
                )
            )
        )
        await self._wait_until(
            lambda: any(c.get("type") == "call.dial" and c.get("callType") == "video" for c in self.sock.commands)
        )
        dial_cmd1 = next(c for c in self.sock.commands if c.get("type") == "call.dial")
        self.assertIs(dial_cmd1.get("cameraEnabled"), True)
        await self.b._teardown_active_voip_call(discard_tg=True)
        self.b._active_calls["gvid-seq-1"]["terminal"] = True

        # 2) Group VOICE call -> starts with CAPTURE.camera = None, then seamlessly upgrades mid-call when remote video
        # arrives OR owner turns on camera in Telegram!
        self.sock.commands.clear()
        self.media = _FakeMediaSocket()
        await self.b.on_tg_message(tg_event(-730, 82, "/call"))
        gcard2 = self.b.bot.sent[-1]
        pick2 = next(d for _, d in _callback_buttons(gcard2) if d.startswith(b"dialp:") and d.endswith(b":t0"))
        await self.b.on_bot_callback(_CallbackEvent(999, pick2, chat_id=-730, msg_id=gcard2.id))
        voice_cb2 = next(d for _, d in _callback_buttons(gcard2) if d.startswith(b"voipd:") and d.endswith(b":voice"))
        await self.b.on_bot_callback(_CallbackEvent(999, voice_cb2, chat_id=-730, msg_id=gcard2.id))
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        req_c2 = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        self.assertFalse(req_c2.video)
        self.assertIsNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera)
        self.assertIsNotNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.PLAYBACK))].camera)

        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c2.protocol,
                )
            )
        )
        await self._wait_until(lambda: self.b.has_voip_session("gvid-seq-2"))
        ready2 = next(c for c in self.sock.commands if c.get("type") == "call.ready" and c.get("ready"))
        self.assertIn("video", ready2)

        self.ntg.external_frames.clear()
        await self.media.queue.put(
            {
                "type": "track.added",
                "callId": "gvid-seq-2",
                "track": {"media": "video", "id": 601, "direction": "receive", "participantId": "p1", "active": True, "format": {"codec": "jpeg"}},
            }
        )
        await self.media.queue.put(
            {"type": "video.frame", "trackId": 601, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": _make_jpeg_bytes(160, 120)}
        )
        await self._wait_until(
            lambda: any(f[1] == self.ntg_mod.StreamDevice.CAMERA for f in self.ntg.external_frames)
        )
        self.assertIsNotNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera)

        self.ntg.emit_remote_source(999, self.ntg_mod.StreamDevice.CAMERA, self.ntg_mod.StreamStatus.ACTIVE)
        await self._wait_until(
            lambda: any(c.get("type") == "call.camera" and c.get("enabled") is True for c in self.sock.commands)
        )
        await self._wait_until(
            lambda: any(s.get("type") == "track.start" and s.get("trackId") == 65537 for s in self.media.sent)
        )
        await self.b._teardown_active_voip_call(discard_tg=True)
        self.b._active_calls["gvid-seq-2"]["terminal"] = True

        # 3) Reverse incoming Telegram VIDEO call from owner bridges a selected group /call picker as group video!
        self.sock.commands.clear()
        self.media = _FakeMediaSocket()
        await self.b.on_tg_message(tg_event(-730, 83, "/call"))
        gcard3 = self.b.bot.sent[-1]
        pick3 = next(d for _, d in _callback_buttons(gcard3) if d.startswith(b"dialp:") and d.endswith(b":t0"))
        await self.b.on_bot_callback(_CallbackEvent(999, pick3, chat_id=-730, msg_id=gcard3.id))

        proto = types.PhoneCallProtocol(
            min_layer=92, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["8.0.0"]
        )
        conn = types.PhoneConnectionWebrtc(
            id=1, ip="149.154.167.91", ipv6="", port=32000, username="u", password="p", turn=True, stun=True
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=5901,
                    access_hash=901,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x55" * 32,
                    protocol=proto,
                    video=True,
                )
            )
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCall(
                    id=5901,
                    access_hash=901,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_or_b=b"\xee" * 256,
                    key_fingerprint=987654321,
                    protocol=proto,
                    connections=[conn],
                    start_date=1700000001,
                    p2p_allowed=True,
                )
            )
        )
        await self._wait_until(
            lambda: any(
                c.get("type") == "call.dial"
                and c.get("callType") == "video"
                and (c.get("target") or {}).get("kind") == "conference"
                for c in self.sock.commands
            )
        )
        await self.b._teardown_active_voip_call(discard_tg=True)
        self.b._active_calls["gvid-seq-3"]["terminal"] = True

        # 4) Reverse incoming Telegram VIDEO call from owner also joins a live unjoined conference video invitation!
        self.sock.commands.clear()
        self.media = _FakeMediaSocket()
        await self.b.handle_call_event(
            {
                "type": "conference.invitations",
                "invitations": [
                    {
                        "invitationId": "inv-rev-vid",
                        "revision": 1,
                        "callType": "video",
                        "groupId": "room1@chatroom",
                        "callerId": "wxid_alice",
                    }
                ],
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        # Simulate ring missed/timed out while invitation stays live in WeChat
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(
                    id=self.b._active_voip_call["tg_call_id"],
                    reason=types.PhoneCallDiscardReasonMissed(),
                )
            )
        )
        await self._wait_until(lambda: self.b._active_voip_call is None)

        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=5902,
                    access_hash=902,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x66" * 32,
                    protocol=proto,
                    video=True,
                )
            )
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCall(
                    id=5902,
                    access_hash=902,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_or_b=b"\xee" * 256,
                    key_fingerprint=987654321,
                    protocol=proto,
                    connections=[conn],
                    start_date=1700000001,
                    p2p_allowed=True,
                )
            )
        )
        await self._wait_until(
            lambda: any(
                c.get("type") == "call.join"
                and c.get("invitationId") == "inv-rev-vid"
                and c.get("cameraEnabled") is True
                for c in self.sock.commands
            )
        )
        await self.b._teardown_active_voip_call(discard_tg=True)
        self.b._active_calls["gvid-seq-4"]["terminal"] = True


class VoipReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("room1@chatroom", "Project Team", kind="group")
        user_c = _RecordingFakeUser()
        user_c.me = SimpleNamespace(
            id=999, first_name="MainOwner", last_name="", username="main_owner", phone="15559990000"
        )
        user_c.get_me = lambda: asyncio.sleep(0, result=user_c.me)
        self.voip_client = FakeVoipClient(authorized=True, me_id=777, need_2fa=False)
        self.voip_client.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
        self.ntg_mod, self.ntg = make_fake_ntgcalls_module()
        self.b = Bridge(
            cfg,
            user_client=user_c,
            bot_client=FakeBot(),
            voip_client=self.voip_client,
            ntg_module=self.ntg_mod,
        )
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot", id=10)
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.owner_id = 999
        self.b.me = user_c.me
        await self.b.wx.resolve_account()
        await self.b.start_voip_if_authorized()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        self.media = _FakeMediaSocket()
        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                        }
                    ],
                    "receiveTracks": [],
                },
            ),
        )
        await self.b.handle_call_event(
            {
                "type": "hello",
                "protocolVersion": 4,
                "clientId": "ctl-reg",
                "conferenceInvitations": [],
                "capabilities": {
                    "directAudio": True,
                    "directVideo": True,
                    "conferenceAudio": True,
                    "conferenceJoin": True,
                    "conferenceCreate": True,
                },
            }
        )

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def _wait_until(self, pred, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not pred():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("Condition not met within timeout")
            await asyncio.sleep(0.015)

    def test_dockerfile_enables_all_required_voip_ffmpeg_filters(self):
        import re

        dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
        m = re.search(r"--enable-filter=([a-z0-9_,]+)", dockerfile)
        self.assertIsNotNone(m, "Dockerfile must specify --enable-filter")
        assert m is not None
        enabled = set(m.group(1).split(","))
        required = {"scale", "pad", "format", "transpose", "hflip", "vflip"}
        self.assertEqual(required - enabled, set(), f"Dockerfile missing FFmpeg filters: {required - enabled}")
        self.assertIn("pad=", dockerfile, "Dockerfile smoke test should exercise the pad filter")

    async def test_large_h264_idr_over_64kb_not_truncated_by_encoder_reader(self):
        # Simulate an ffmpeg stdout StreamReader emitting a 100 KiB single-slice IDR AU across 2 pipe chunks 12ms apart
        big_idr = (
            b"\x00\x00\x00\x01\x09\xf0"
            b"\x00\x00\x00\x01\x67\x42\x00\x1f\x95\xa8\x14\x01\x6e\x40"
            b"\x00\x00\x00\x01\x68\xce\x3c\x80"
            b"\x00\x00\x00\x01\x65\x88" + (b"\x5a" * 105_000)
        )
        emitted: list[tuple[int, int, bytes]] = []
        enc = FFmpegVideoEncoder(
            codec="h264",
            max_width=1280,
            max_height=720,
            max_fps=20,
            on_packet=lambda k, fl, p: self._append_async(emitted, (k, fl, p)),
        )
        reader = asyncio.StreamReader()
        fake_proc = SimpleNamespace(stdout=reader, stdin=None, stderr=None, returncode=None)
        enc._proc = fake_proc  # type: ignore[assignment]
        task = asyncio.create_task(enc._reader_loop(fake_proc, "h264"))  # type: ignore[arg-type]
        try:
            reader.feed_data(big_idr[:65536])
            await asyncio.sleep(0.015)  # > old 5ms timeout!
            reader.feed_data(big_idr[65536:])
            reader.feed_eof()
            await asyncio.wait_for(task, timeout=1.0)
            self.assertEqual(len(emitted), 1)
            self.assertEqual(len(emitted[0][2]), len(big_idr))
            self.assertEqual(emitted[0][1] & 0x01, 0x01)
        finally:
            if not task.done():
                task.cancel()

    async def test_h264_encoder_low_latency_flush_inflight_idr_dedup_same_aspect_resize_and_decoder_padding(self):
        from unittest import mock
        import time

        # 1) Encoder _reader_loop must flush <32 KiB non-IDR P-frames in <15ms (not a hard 30ms timeout per frame)
        idr_au = (
            b"\x00\x00\x00\x01\x09\xf0"
            b"\x00\x00\x00\x01\x67\x42\xc0\x1e\xd9\x01\x40\x5f\xf2\xe0\x22\x00\x00\x03\x00\x02\x00\x00\x03\x00\x64\x1e\x2c\x5c\x90"
            b"\x00\x00\x00\x01\x68\xcb\x83\xcb\x20"
            b"\x00\x00\x00\x01\x65\x88" + (b"\x44" * 8000)
        )
        p_au = b"\x00\x00\x00\x01\x09\xf0\x00\x00\x00\x01\x41\x9a" + (b"\x33" * 4000)
        emitted_times: list[float] = []
        emitted_pkts: list[tuple[int, int, bytes]] = []

        async def _on_enc_pkt(k: int, fl: int, p: bytes) -> None:
            emitted_times.append(time.perf_counter())
            emitted_pkts.append((k, fl, p))

        enc = FFmpegVideoEncoder(codec="h264", max_width=1280, max_height=720, max_fps=20, on_packet=_on_enc_pkt)
        enc.codec = "h264"
        reader = asyncio.StreamReader()
        fake_proc = SimpleNamespace(stdout=reader, stdin=None, stderr=None, returncode=None)
        enc._proc = fake_proc  # type: ignore[assignment]
        rtask = asyncio.create_task(enc._reader_loop(fake_proc, "h264"))  # type: ignore[arg-type]
        try:
            reader.feed_data(idr_au)
            await self._wait_until(lambda: len(emitted_pkts) == 1, timeout=1.0)
            p_latencies_ms: list[float] = []
            for _ in range(3):
                t_feed = time.perf_counter()
                prev_len = len(emitted_pkts)
                reader.feed_data(p_au)
                await self._wait_until(lambda n=prev_len: len(emitted_pkts) > n, timeout=1.0)
                p_latencies_ms.append((emitted_times[-1] - t_feed) * 1000.0)
            self.assertLess(
                max(p_latencies_ms),
                18.0,
                f"Encoder _reader_loop added excessive per-frame timeout delay: {p_latencies_ms}ms",
            )
        finally:
            reader.feed_eof()
            await asyncio.wait_for(rtask, timeout=1.0)

        # 2) Encoder deduplicates force_keyframe() while initial IDR is already pending & scales same-aspect WebRTC
        # resolution drops (640x360 -> 320x180) without killing/restarting ffmpeg subprocess
        spawned_procs: list[SimpleNamespace] = []
        stdin_writes: list[bytes] = []

        class _RecStdin:
            def write(self, b: bytes) -> None:
                stdin_writes.append(bytes(b))

            async def drain(self) -> None:
                return None

            def close(self) -> None:
                return None

        async def _fake_spawn(*cmd, **kw):
            p = SimpleNamespace(
                stdin=_RecStdin(),
                stdout=asyncio.StreamReader(),
                stderr=asyncio.StreamReader(),
                returncode=None,
                kill=lambda: None,
                wait=lambda: asyncio.sleep(0),
            )
            p.stderr.feed_eof()
            spawned_procs.append(p)
            return p

        enc2 = FFmpegVideoEncoder(
            codec="h264",
            max_width=1280,
            max_height=720,
            max_fps=24,
            on_packet=lambda k, fl, p: asyncio.sleep(0),
            ffmpeg_path="fake-ffmpeg",
        )
        enc2.codec = "h264"
        with mock.patch("bridge.voip_media.asyncio.create_subprocess_exec", side_effect=_fake_spawn):
            try:
                await enc2.push_i420(_make_i420_quadrant_frame(640, 360), 640, 360, rotation_deg=90)
                await self._wait_until(lambda: len(stdin_writes) == 1, timeout=1.0)
                self.assertEqual(len(spawned_procs), 1)
                self.assertEqual(len(stdin_writes[0]), 640 * 360 * 3 // 2)

                # Duplicate force_keyframe() while first IDR is still pending must NOT respawn ffmpeg
                enc2.force_keyframe()
                await asyncio.sleep(0.22)
                await enc2.push_i420(_make_i420_quadrant_frame(640, 360), 640, 360, rotation_deg=90)
                await self._wait_until(lambda: len(stdin_writes) == 2, timeout=1.0)
                self.assertEqual(len(spawned_procs), 1, "Duplicate force_keyframe while IDR pending killed ffmpeg")

                # Same-aspect WebRTC step-down (320x180, 16:9, rot=90) scales into running 640x360 pipe (0 respawns)
                await asyncio.sleep(0.05)
                await enc2.push_i420(_make_i420_quadrant_frame(320, 180), 320, 180, rotation_deg=90)
                await self._wait_until(lambda: len(stdin_writes) == 3, timeout=1.0)
                self.assertEqual(len(spawned_procs), 1, "Same-aspect WebRTC resolution step killed ffmpeg")
                self.assertEqual(len(stdin_writes[2]), 640 * 360 * 3 // 2)
            finally:
                for p in spawned_procs:
                    p.stdout.feed_eof()
                await enc2.close()

        # 3) Decoder primes frame #0 to 32 KiB and frames #1..2 to 4 KiB (so FFmpeg startup probing exits cleanly on
        # Linux pipe2), then writes compact (<512B) steady-state P-frames (#3+) without 4 KiB zero-pad, and drops
        # post-discontinuity P-frames while immediately requesting a fresh keyframe
        dec_stdin_writes: list[bytes] = []
        dec_procs: list[SimpleNamespace] = []

        async def _fake_dec_spawn(*cmd, **kw):
            class _DecIn:
                def write(self, b: bytes) -> None:
                    dec_stdin_writes.append(bytes(b))

                async def drain(self) -> None:
                    return None

                def close(self) -> None:
                    return None

            p = SimpleNamespace(
                stdin=_DecIn(),
                stdout=asyncio.StreamReader(),
                stderr=asyncio.StreamReader(),
                returncode=None,
                kill=lambda: None,
                wait=lambda: asyncio.sleep(0),
            )
            p.stderr.feed_eof()
            dec_procs.append(p)
            return p

        kf_needed: list[int] = []
        dec = FFmpegVideoDecoder(
            out_width=320,
            out_height=180,
            on_frame=lambda raw, w, h, r: asyncio.sleep(0),
            on_keyframe_needed=lambda: self._append_async(kf_needed, 1),
            keyframe_cooldown=0.0,
            ffmpeg_path="fake-ffmpeg",
        )
        small_idr = (
            b"\x00\x00\x00\x01\x67\x42\xc0\x1e\xd9\x01\x40\x5f\xf2\xe0\x22\x00\x00\x03\x00\x02\x00\x00\x03\x00\x64\x1e\x2c\x5c\x90"
            b"\x00\x00\x00\x01\x68\xcb\x83\xcb\x20"
            b"\x00\x00\x00\x01\x65\x88" + (b"\x11" * 120)
        )
        small_p = b"\x00\x00\x00\x01\x41\x9a" + (b"\x22" * 140)
        with mock.patch("bridge.voip_media.asyncio.create_subprocess_exec", side_effect=_fake_dec_spawn):
            try:
                await dec.push_packet(WXCM_KIND_H264, 0x01, small_idr)
                await self._wait_until(lambda: len(dec_stdin_writes) == 1, timeout=1.0)
                self.assertGreaterEqual(len(dec_stdin_writes[0]), 32768)

                await dec.push_packet(WXCM_KIND_H264, 0x00, small_p)
                await dec.push_packet(WXCM_KIND_H264, 0x00, small_p)
                await dec.push_packet(WXCM_KIND_H264, 0x00, small_p)
                normal_p = b"\x00\x00\x00\x01\x41\x9a" + (b"\x33" * 1500)
                await dec.push_packet(WXCM_KIND_H264, 0x00, normal_p)
                await self._wait_until(lambda: len(dec_stdin_writes) == 5, timeout=1.0)
                self.assertEqual(len(dec_stdin_writes[1]), 4096)
                self.assertEqual(len(dec_stdin_writes[2]), 4096)
                self.assertEqual(len(dec_stdin_writes[3]), 1024)
                self.assertEqual(len(dec_stdin_writes[4]), len(normal_p) + 6 + 4)

                # Post-drop discontinuity P-frame via VoipCallSession._on_wx_video_frame must request keyframe & skip decode
                await dec.push_packet(WXCM_KIND_H264, 0x00, small_p, discontinuity=True)
                await asyncio.sleep(0.02)
                self.assertEqual(len(dec_stdin_writes), 5, "Broken P-frame after discontinuity must not reach decoder")
                self.assertEqual(len(kf_needed), 1)
            finally:
                for p in dec_procs:
                    p.stdout.feed_eof()
                await dec.close()

    async def test_reverse_call_aborted_before_confirm_resets_offer_and_dial_flags(self):
        proto = types.PhoneCallProtocol(
            min_layer=92, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["8.0.0"]
        )
        # 1) Reverse call targeting a pending 1v1 offer, discarded BEFORE PhoneCall confirm arrives
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "rev-abort-offer",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_alice",
                },
            }
        )
        # Stop outgoing ring so we can test reverse call on the still-offered entry
        await self.b._teardown_active_voip_call(discard_tg=False)
        entry = self.b._active_calls["rev-abort-offer"]

        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=6101,
                    access_hash=111,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x33" * 32,
                    protocol=proto,
                )
            )
        )
        # Caller hangs up before PhoneCall confirm arrives
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=6101, reason=types.PhoneCallDiscardReasonHangup())
            )
        )
        self.assertIsNone(entry.get("claimed_by"))
        self.assertFalse(entry.get("answering"))
        self.assertFalse(any(c.get("type") == "call.hangup" for c in self.sock.commands))
        entry["terminal"] = True
        entry["stage"] = "ended"

        # 2) Reverse call targeting a /call dial request, discarded BEFORE PhoneCall confirm arrives
        self.b.store.link("wxid_alice", -710, "Alice")
        await self.b.on_tg_message(tg_event(-710, 41, "/call"))
        req = next(iter(self.b._dial_requests.values()))
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallRequested(
                    id=6102,
                    access_hash=222,
                    date=1700000000,
                    admin_id=999,
                    participant_id=777,
                    g_a_hash=b"\x44" * 32,
                    protocol=proto,
                )
            )
        )
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=6102, reason=types.PhoneCallDiscardReasonHangup())
            )
        )
        self.assertFalse(req.get("dialing"))
        self.assertIsNone(req.get("claimed_by"))

    async def test_non_user_discard_reasons_do_not_reject_wechat_offer(self):
        # PhoneCallEmpty or PhoneCallDiscardReasonDisconnect must NOT reject the WeChat call
        for idx, pcall_ev in enumerate(
            (
                types.PhoneCallEmpty(id=9001),
                types.PhoneCallDiscarded(id=9002, reason=types.PhoneCallDiscardReasonDisconnect()),
            ),
            start=1,
        ):
            cid = f"net-drop-{idx}"
            await self.b.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": cid,
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            for _ in range(40):
                if (self.b._active_voip_call or {}).get("tg_call_id") is not None:
                    break
                await asyncio.sleep(0.01)
            await self.voip_client.fire_raw(types.UpdatePhoneCall(phone_call=pcall_ev))
            await asyncio.sleep(0.02)
            self.assertFalse(any(c.get("type") == "call.reject" for c in self.sock.commands))
            self.assertFalse(self.b._active_calls[cid]["terminal"])
            self.b._active_calls[cid]["terminal"] = True

    async def test_ntg_threadsafe_closed_loop_capture_filter_buffer_copy_and_reflector_servers(self):
        import threading
        from bridge.voip import _rtc_servers_from_connections

        # 1) Reflector PhoneConnection + WebRTC PhoneConnectionWebrtc conversion
        refl = types.PhoneConnection(
            id=7, ip="91.108.56.1", ipv6="::1", port=599, peer_tag=b"\x01\x02\x03\x04" * 4, tcp=True
        )
        wrtc = types.PhoneConnectionWebrtc(
            id=8, ip="149.154.167.2", ipv6="", port=32000, username="u", password="p", turn=True, stun=False
        )
        servers = _rtc_servers_from_connections(self.ntg_mod, [refl, wrtc])
        self.assertEqual(len(servers), 2)
        self.assertTrue(servers[0].tcp)
        self.assertEqual(servers[0].peer_tag, b"\x01\x02\x03\x04" * 4)
        self.assertEqual(servers[1].username, "u")

        # 2) Start an active voice call to verify CAPTURE filter, buffer copy, and FAILED connection teardown
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "ts-1",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "voice",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "ownerToken": "ot-ts1"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {"callId": "ts-1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
            }
        )
        for _ in range(40):
            if (self.b._active_voip_call or {}).get("tg_call_id") is not None:
                break
            await asyncio.sleep(0.01)
        req_c = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=req_c.random_id if False else self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c.protocol,
                )
            )
        )
        for _ in range(40):
            if any(s.get("type") == "track.start" for s in self.media.sent):
                break
            await asyncio.sleep(0.015)

        # CAPTURE mode callback must be ignored (never echoed to WeChat TX!)
        self.ntg._frames_cb(
            999,
            self.ntg_mod.StreamMode.CAPTURE,
            self.ntg_mod.StreamDevice.MICROPHONE,
            [
                self.ntg_mod.Frame(
                    ssrc=1,
                    data=b"\x11\x22" * 320,
                    frame_data=self.ntg_mod.FrameData(1, self.ntg_mod.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                )
            ],
        )
        await asyncio.sleep(0.03)
        self.assertEqual(self.media.sent_bytes, [])

        # Mutable buffer overwritten immediately after PLAYBACK callback must NOT corrupt queued frame bytes!
        backing = bytearray(b"\x34\x12" * 320)
        self.ntg._frames_cb(
            999,
            self.ntg_mod.StreamMode.PLAYBACK,
            self.ntg_mod.StreamDevice.MICROPHONE,
            [
                self.ntg_mod.Frame(
                    ssrc=1,
                    data=backing,
                    frame_data=self.ntg_mod.FrameData(2, self.ntg_mod.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                )
            ],
        )
        backing[:] = b"\x00" * 640
        for _ in range(40):
            if self.media.sent_bytes:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(self.media.sent_bytes), 1)
        parsed = decode_wxcm_frame(self.media.sent_bytes[0])
        assert parsed is not None
        self.assertEqual(parsed["payload"], b"\x34\x12" * 320)

        # ConnectionState.FAILED tears down wedged active VoIP call
        self.ntg._conn_cb(999, SimpleNamespace(state=SimpleNamespace(name="FAILED")))
        for _ in range(40):
            if self.b._active_voip_call is None:
                break
            await asyncio.sleep(0.015)
        self.assertIsNone(self.b._active_voip_call)

        # Closed event loop must not raise RuntimeError on C++ worker thread
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        thread_errors: list[BaseException] = []

        def _worker():
            try:
                from bridge.voip import _schedule_from_ntg
                _schedule_from_ntg(closed_loop, lambda: None)
            except BaseException as exc:
                thread_errors.append(exc)

        th = threading.Thread(target=_worker)
        th.start()
        th.join()
        self.assertEqual(thread_errors, [])

    async def test_2fa_password_with_leading_slash_and_spaces_preserved_and_deleted(self):
        self.b._voip_login_step = "password"
        self.voip_client.authorized = False
        self.voip_client.expected_password = " /slash-pass "
        deleted_ids: list[int] = []
        ev = _private_ev(999, " /slash-pass ", deleted=deleted_ids, msg_id=91)
        await self.b.on_bot_private(ev)
        self.assertEqual(deleted_ids, [91])
        self.assertTrue(self.voip_client.authorized)

    async def test_decoder_stops_ffmpeg_when_switching_from_h264_to_jpeg(self):
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not ffmpeg_supports_libx264(ffmpeg):
            self.skipTest("libx264 required")
        h264_pkts: list[tuple[int, int, bytes]] = []
        enc = FFmpegVideoEncoder(
            codec="h264",
            max_width=320,
            max_height=240,
            max_fps=15,
            on_packet=lambda k, fl, p: self._append_async(h264_pkts, (k, fl, p)),
            ffmpeg_path=ffmpeg,
        )
        dec_frames: list[tuple[int, int]] = []
        dec = FFmpegVideoDecoder(
            out_width=160,
            out_height=160,
            on_frame=lambda raw, w, h, r: self._append_async(dec_frames, (w, h)),
            ffmpeg_path=ffmpeg,
        )
        try:
            src = _make_i420_quadrant_frame(160, 120)
            for _ in range(4):
                await enc.push_i420(src, 160, 120, 0)
                await asyncio.sleep(0.05)
            for _ in range(40):
                if len(h264_pkts) >= 3:
                    break
                await asyncio.sleep(0.03)
            self.assertGreaterEqual(len(h264_pkts), 3)
            for hk, hfl, hp in h264_pkts:
                await dec.push_packet(hk, hfl, hp)
            for _ in range(40):
                if dec._proc is not None:
                    break
                await asyncio.sleep(0.02)
            self.assertIsNotNone(dec._proc)

            # Switching to JPEG stops the FFmpeg child process immediately and discards stale queued H.264 packets
            prev_count = len(dec_frames)
            await dec.push_packet(WXCM_KIND_JPEG, 0, _make_jpeg_bytes(120, 160))
            for _ in range(40):
                if dec._proc is None and len(dec_frames) > prev_count:
                    break
                await asyncio.sleep(0.02)
            self.assertIsNone(dec._proc)
            self.assertEqual(dec_frames[-1], (120, 160))
        finally:
            await enc.close()
            await dec.close()

    @staticmethod
    async def _append_async(lst: list, item) -> None:
        lst.append(item)

    async def test_remote_camera_off_updates_ntg_capture_and_deferred_conf_invite_card_upgrades(self):
        # 1) Remote peer camera toggle updates CAPTURE.camera on ntgcalls
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "cam-state-1",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "video",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "ownerToken": "ot-cam"}
            if cmd["type"] == "call.join":
                return {"type": "command.result", "status": "accepted", "callId": "def-conf-1", "ownerToken": "ot-dc"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "cam-state-1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "video",
                    "callerId": "wxid_alice",
                },
            }
        )
        for _ in range(40):
            if (self.b._active_voip_call or {}).get("tg_call_id") is not None:
                break
            await asyncio.sleep(0.01)
        req_c = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c.protocol,
                )
            )
        )
        for _ in range(40):
            if self.b.has_voip_session("cam-state-1"):
                break
            await asyncio.sleep(0.015)

        await self.b.handle_call_event(
            {
                "type": "call.control",
                "callId": "cam-state-1",
                "participantId": "wxid_alice",
                "control": {"kind": "camera", "enabled": False},
            }
        )
        await asyncio.sleep(0.03)
        self.assertIsNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera)
        await self.b.handle_call_event(
            {
                "type": "call.control",
                "callId": "cam-state-1",
                "participantId": "wxid_alice",
                "control": {"kind": "camera", "enabled": True},
            }
        )
        await asyncio.sleep(0.03)
        self.assertIsNotNone(self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))].camera)
        await self.b._teardown_active_voip_call(discard_tg=True)
        self.b._active_calls["cam-state-1"]["terminal"] = True

        # 2) Deferred group voice invite card finishing AFTER VoIP already joined attaches to active call card
        gate = asyncio.Event()
        orig_ensure = self.b.ensure_chat

        async def slow_ensure(thread):
            await gate.wait()
            return await orig_ensure(thread)

        self.b.ensure_chat = slow_ensure
        from bridge.calls import _DEFER_CALL_CARD

        tok = _DEFER_CALL_CARD.set(True)
        try:
            await self.b.handle_call_event(
                {
                    "type": "conference.invitations",
                    "invitations": [
                        {
                            "invitationId": "inv-def-1",
                            "revision": 1,
                            "callType": "voice",
                            "groupId": "room1@chatroom",
                            "callerId": "wxid_alice",
                        }
                    ],
                }
            )
        finally:
            _DEFER_CALL_CARD.reset(tok)

        for _ in range(40):
            if (self.b._active_voip_call or {}).get("tg_call_id") is not None:
                break
            await asyncio.sleep(0.01)
        req_c2 = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c2.protocol,
                )
            )
        )
        for _ in range(40):
            if "def-conf-1" in self.b._active_calls:
                break
            await asyncio.sleep(0.015)

        gate.set()
        for _ in range(40):
            if self.b._active_calls["def-conf-1"].get("msg_id") is not None:
                break
            await asyncio.sleep(0.015)
        joined_entry = self.b._active_calls["def-conf-1"]
        self.assertIsNotNone(joined_entry.get("msg_id"))
        card = self.b.bot.sent[-1]
        self.assertTrue(any(d.startswith(b"callhup:") for _, d in _callback_buttons(card)))

    async def test_pass2_webapp_midflight_lock_not_clobbered_by_voip_teardown(self):
        cfg_w = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                web_app_url="http://127.0.0.1/wxcall",
                web_app_listen="127.0.0.1:0",
            ),
            Path(self.tmp.name) / "w2.toml",
        )
        voip_c = FakeVoipClient(authorized=True, me_id=777, need_2fa=False)
        voip_c.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
        ntg_mod, _ = make_fake_ntgcalls_module()
        bw = Bridge(cfg_w, user_client=FakeUser(), bot_client=FakeBot(), voip_client=voip_c, ntg_module=ntg_mod)
        await bw.wx.http.aclose()
        bw.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        bw.bot_input = object()
        bw.bot_me = SimpleNamespace(username="mybot", id=10)
        bw.tg_ready.set()
        bw.wx_ready = True
        bw.owner_id = 999
        await bw.wx.resolve_account()
        await bw.start_voip_if_authorized()
        sock = _FakeCallsSocket()
        bw._calls_sock = sock
        answer_gate = asyncio.Event()

        async def slow_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                await answer_gate.wait()
                return {"type": "command.result", "status": "accepted", "ownerToken": "ot-w"}
            return {"type": "command.result", "status": "accepted"}

        sock.on_command = slow_cmd
        await bw.handle_call_event(
            {
                "type": "hello",
                "protocolVersion": 4,
                "clientId": "c-w2",
                "conferenceInvitations": [],
                "capabilities": {"directAudio": True},
            }
        )
        try:
            await bw.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "race-1",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            for _ in range(40):
                if (bw._active_voip_call or {}).get("tg_call_id") is not None:
                    break
                await asyncio.sleep(0.01)
            entry = bw._active_calls["race-1"]
            ans_task = asyncio.create_task(bw.web_app.answer(entry, None))
            await asyncio.sleep(0.02)
            self.assertTrue(entry["answering"])

            # VoIP receives PhoneCallAccepted while WebApp.answer is mid-flight -> tears down VoIP
            # WITHOUT clobbering WebApp's entry["answering"] lock!
            req_c = [r for r in voip_c.requests if type(r).__name__ == "RequestCallRequest"][-1]
            await voip_c.fire_raw(
                types.UpdatePhoneCall(
                    phone_call=types.PhoneCallAccepted(
                        id=bw._active_voip_call["tg_call_id"],
                        access_hash=888000111,
                        date=1700000000,
                        admin_id=777,
                        participant_id=999,
                        g_b=b"\xcc" * 256,
                        protocol=req_c.protocol,
                    )
                )
            )
            self.assertTrue(entry["answering"], "VoIP teardown must not clear WebApp's in-flight answering lock")
            answer_gate.set()
            await ans_task
            self.assertEqual(entry.get("claimed_by"), "webapp")
        finally:
            answer_gate.set()
            await bw.close()
            bw.store.db.close()

    async def test_pass2_retry_login_after_self_owner_rejection_and_voip_calls_killswitch(self):
        # 1) Non-injected voip_user recreated cleanly after self-owner rejection log_out() sets session=None
        created_clients: list[FakeVoipClient] = []

        def _make_fresh_client():
            if not created_clients:
                c = FakeVoipClient(authorized=False, me_id=999, need_2fa=False)  # 1st attempt: mistakenly owner_id!
            else:
                c = FakeVoipClient(authorized=False, me_id=778, need_2fa=False)  # 2nd attempt: valid secondary account
                c.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
            created_clients.append(c)
            return c

        cfg2 = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=12345, api_hash="hash123", bot_token="123:bot"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "relogin.toml",
        )
        ntg_mod, _ = make_fake_ntgcalls_module()
        b2 = Bridge(cfg2, user_client=FakeUser(), bot_client=FakeBot(), ntg_module=ntg_mod)
        orig_ensure = b2._ensure_voip_client

        def _patched_ensure():
            if b2.voip_user is None:
                b2.voip_user = _make_fresh_client()
                b2._voip_handlers_attached = False
            return b2.voip_user

        b2._ensure_voip_client = _patched_ensure
        try:
            self.assertIsNone(b2.voip_user)
            self.assertFalse(b2._voip_client_injected)
            await b2.wx.http.aclose()
            b2.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler))
            b2.bot_me = SimpleNamespace(username="mybot", id=10)
            b2.tg_ready.set()
            b2.owner_id = 999
            # 1st login attempt with owner_id (999) -> rejected and logged out (session becomes None)
            await b2.on_bot_callback(_CallbackEvent(999, b"voip:phone"))
            await b2.on_bot_private(_private_ev(999, "+15559990000"))
            for d in "54321":
                await b2.on_bot_callback(_CallbackEvent(999, f"voip:k:{d}".encode()))
            await b2.on_bot_callback(_CallbackEvent(999, b"voip:k:submit"))
            self.assertFalse(b2.voip_ready)

            # 2nd login attempt immediately afterwards must create a fresh client and succeed without ValueError!
            await b2.on_bot_callback(_CallbackEvent(999, b"voip:phone"))
            await b2.on_bot_private(_private_ev(999, "+15550002222"))
            for d in "54321":
                await b2.on_bot_callback(_CallbackEvent(999, f"voip:k:{d}".encode()))
            await b2.on_bot_callback(_CallbackEvent(999, b"voip:k:submit"))
            self.assertEqual(len(created_clients), 2)
            self.assertTrue(b2.voip_ready)

            # 2) VOIP_CALLS=false config kill-switch overrides persisted store["voip_enabled"] == "1"
            b2.store.set("voip_enabled", "1")
            b2.cfg.bridge.voip_calls = False
            self.assertFalse(b2.voip_enabled)
        finally:
            b2._ensure_voip_client = orig_ensure
            await b2.close()
            b2.store.db.close()

    async def test_pass2_stale_call_id_ignored_missed_dial_resets_and_portrait_jpeg_clamping(self):
        # 1) Portrait JPEG bounds (480x640) preserved without shrinking to 480x480
        enc_p = FFmpegVideoEncoder(
            codec="jpeg", max_width=480, max_height=640, max_fps=15, on_packet=lambda *_: asyncio.sleep(0)
        )
        self.assertEqual((enc_p.max_width, enc_p.max_height), (480, 640))
        enc_p.update_limits(codec="jpeg", max_width=480, max_height=640)
        self.assertEqual((enc_p.max_width, enc_p.max_height), (480, 640))
        self.b.cfg.bridge.voip_video_codec = "jpeg"
        self.b._calls_video_caps = {"maxWidth": 480, "maxHeight": 640, "maxFps": 15}
        vcaps = self.b._voip_ready_video_caps()
        self.assertEqual((vcaps["maxWidth"], vcaps["maxHeight"]), (480, 640))
        self.b.cfg.bridge.voip_video_codec = "h264"

        # 2) Outgoing callback-ring ending with Missed updates dial card status instead of staying stuck on "正在回拨"
        self.b.store.link("wxid_alice", -720, "Alice")
        await self.b.on_tg_message(tg_event(-720, 51, "/call"))
        dcard = self.b.bot.sent[-1]
        v_cb = next(d for _, d in _callback_buttons(dcard) if d.startswith(b"voipd:") and d.endswith(b":voice"))
        await self.b.on_bot_callback(_CallbackEvent(999, v_cb, chat_id=-720, msg_id=dcard.id))
        for _ in range(40):
            if (self.b._active_voip_call or {}).get("tg_call_id") is not None:
                break
            await asyncio.sleep(0.01)
        old_tg_id = self.b._active_voip_call["tg_call_id"]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallDiscarded(id=old_tg_id, reason=types.PhoneCallDiscardReasonMissed())
            )
        )
        self.assertNotIn("正在回拨", dcard.text)

        # 3) Stale PhoneCallDiscarded from old_tg_id while a new call is still awaiting update_voip_profile (tg_call_id=None)
        prof_gate = asyncio.Event()
        orig_upd = self.b.update_voip_profile

        async def slow_upd(*a, **kw):
            await prof_gate.wait()
            return True

        self.b.update_voip_profile = slow_upd
        try:
            await self.b.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "fresh-offer-1",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "voice",
                        "callerId": "wxid_alice",
                    },
                }
            )
            self.assertIsNotNone(self.b._active_voip_call)
            self.assertIsNone(self.b._active_voip_call.get("tg_call_id"))
            # Fire late duplicate discard for old_tg_id -> must NOT tear down or reject fresh-offer-1!
            await self.voip_client.fire_raw(
                types.UpdatePhoneCall(
                    phone_call=types.PhoneCallDiscarded(id=old_tg_id, reason=types.PhoneCallDiscardReasonBusy())
                )
            )
            self.assertIsNotNone(self.b._active_voip_call)
            self.assertFalse(self.b._active_calls["fresh-offer-1"]["terminal"])
        finally:
            self.b.update_voip_profile = orig_upd
            prof_gate.set()
            await asyncio.sleep(0.03)

    async def test_pass2_decoder_rotation_change_without_restart_and_large_stderr_drain(self):
        # 1) _drain_ffmpeg_stderr must drain >64 KiB until EOF without exiting after 8 KiB
        from bridge.voip_media import _drain_ffmpeg_stderr

        stderr_reader = asyncio.StreamReader()
        fake_p = SimpleNamespace(stderr=stderr_reader)
        drain_t = asyncio.create_task(_drain_ffmpeg_stderr(fake_p, "test-enc"))  # type: ignore[arg-type]
        for _ in range(12):  # 12 * 8192 = 98304 bytes (> 64 KiB OS pipe buffer)
            stderr_reader.feed_data(b"warning line\n" * 630)
            await asyncio.sleep(0.002)
        self.assertFalse(drain_t.done(), "_drain_ffmpeg_stderr exited before EOF!")
        stderr_reader.feed_eof()
        await asyncio.wait_for(drain_t, timeout=1.0)

        # 2) FFmpegVideoDecoder mid-GOP rotation flag change does NOT kill/restart ffmpeg
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not ffmpeg_supports_libx264(ffmpeg):
            return
        pkts: list[tuple[int, int, bytes]] = []
        enc = FFmpegVideoEncoder(
            codec="h264",
            max_width=320,
            max_height=240,
            max_fps=15,
            on_packet=lambda k, fl, p: self._append_async(pkts, (k, fl, p)),
            ffmpeg_path=ffmpeg,
        )
        decoded_rots: list[int] = []
        kf_reqs: list[int] = []
        dec = FFmpegVideoDecoder(
            out_width=160,
            out_height=120,
            on_frame=lambda raw, w, h, r: self._append_async(decoded_rots, r),
            on_keyframe_needed=lambda: self._append_async(kf_reqs, 1),
            keyframe_cooldown=0.0,
            ffmpeg_path=ffmpeg,
        )
        try:
            src = _make_i420_quadrant_frame(160, 120)
            await enc.push_i420(src, 160, 120, rotation_deg=0)
            await self._wait_until(lambda: len(pkts) >= 1, timeout=4.0)
            deadline = asyncio.get_running_loop().time() + 5.0
            while len(pkts) < 8 and asyncio.get_running_loop().time() < deadline:
                await enc.push_i420(src, 160, 120, rotation_deg=90)
                await asyncio.sleep(0.07)
            await self._wait_until(lambda: len(pkts) >= 6, timeout=4.0)
            await dec.push_packet(pkts[0][0], pkts[0][1] & ~0x0C, pkts[0][2])  # IDR rot=0
            await self._wait_until(lambda: dec._proc is not None, timeout=4.0)
            first_pid = dec._proc.pid if dec._proc else None
            self.assertIsNotNone(first_pid)
            for pkt in pkts[1:8]:
                await dec.push_packet(pkt[0], (pkt[1] & ~0x0C) | 0x04, pkt[2])  # P-frames rot=90
            await self._wait_until(lambda: len(decoded_rots) >= 2, timeout=4.0)
            self.assertEqual(dec._proc.pid if dec._proc else None, first_pid)
            self.assertEqual(decoded_rots[:2], [0, 90])

            # Unexpected decoder exit must demand a fresh keyframe before accepting inter-coded P-frames
            assert dec._proc is not None
            dec._proc.kill()
            await dec._proc.wait()
            await asyncio.sleep(0.03)
            await dec.push_packet(pkts[1][0], pkts[1][1] & ~0x01, pkts[1][2])  # P-frame after decoder death
            await asyncio.sleep(0.03)
            self.assertGreaterEqual(len(kf_reqs), 1)
        finally:
            await enc.close()
            await dec.close()

    async def test_pass2_handshake_tg_fail_test_ring_cancel_stop_proc_cancel_and_ntg_scalar_copy(self):
        # 1) _terminate_proc cancelled mid-wait still closes stdout/stderr transports
        from bridge.voip_media import _terminate_proc

        closed_transports: list[str] = []

        class _FakeTr:
            def __init__(self, name: str):
                self.name = name

            def close(self):
                closed_transports.append(self.name)

        hang_wait = asyncio.Event()

        class _FakeProc:
            returncode = None
            stdin = SimpleNamespace(close=lambda: closed_transports.append("stdin"))
            stdout = SimpleNamespace(_transport=_FakeTr("stdout"))
            stderr = SimpleNamespace(_transport=_FakeTr("stderr"))

            def kill(self):
                pass

            async def wait(self):
                await hang_wait.wait()

        term_task = asyncio.create_task(_terminate_proc(_FakeProc()))  # type: ignore[arg-type]
        await asyncio.sleep(0.01)
        term_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await term_task
        self.assertIn("stdout", closed_transports)
        self.assertIn("stderr", closed_transports)

        # 2) C++ callback objects mutated immediately after callback return must not corrupt scheduled values
        self.b._ensure_ntg()
        self.b.store.link("wxid_alice", -730, "Alice")

        # 3) Handshake failure where wx_coro succeeds (call.answer accepted) and tg_coro raises -> marks card terminal & syncs
        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                return {"type": "command.result", "status": "accepted", "ownerToken": "tok-hf"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "hf-1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        card = self.b.bot.sent[-1]
        entry = self.b._active_calls["hf-1"]
        req_call = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        orig_confirm = self.b._confirm_and_connect_tg_p2p

        async def fail_confirm(*a, **kw):
            raise RuntimeError("confirm boom")

        self.b._confirm_and_connect_tg_p2p = fail_confirm
        try:
            await self.voip_client.fire_raw(
                types.UpdatePhoneCall(
                    phone_call=types.PhoneCallAccepted(
                        id=self.b._active_voip_call["tg_call_id"],
                        access_hash=888000111,
                        date=1700000000,
                        admin_id=777,
                        participant_id=999,
                        g_b=b"\xcc" * 256,
                        protocol=req_call.protocol,
                    )
                )
            )
        finally:
            self.b._confirm_and_connect_tg_p2p = orig_confirm
        self.assertTrue(entry["terminal"], "WeChat call entry must be marked terminal when TG confirm fails after answer")
        self.assertNotIn("正在接通", card.text)

        # 4) start_voip_test_ring cancelled mid-RequestCallRequest stops ntg and sends DiscardCallRequest
        rpc_started = asyncio.Event()
        rpc_release = asyncio.Event()

        async def before_rpc(req):
            if type(req).__name__ == "RequestCallRequest":
                rpc_started.set()
                await rpc_release.wait()

        self.voip_client.before_request = before_rpc
        try:
            ring_t = asyncio.create_task(self.b.start_voip_test_ring())
            await asyncio.wait_for(rpc_started.wait(), timeout=1.0)
            # Teardown mid-RPC (e.g., user hits logout/shutdown while RequestCallRequest is in flight)
            await self.b._teardown_active_voip_call(discard_tg=True, reason="hangup")
            discards_before = len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"])
            rpc_release.set()
            ok = await ring_t
            self.assertFalse(ok)
            self.assertGreater(
                len([r for r in self.voip_client.requests if type(r).__name__ == "DiscardCallRequest"]),
                discards_before,
            )
        finally:
            rpc_release.set()
            self.voip_client.before_request = None

        # 5) C++ callback scalar copy check for on_connection_change
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "cpp-mut-1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "voice",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        mutable_info = SimpleNamespace(state=SimpleNamespace(name="FAILED"))
        assert self.ntg._conn_cb is not None
        self.ntg._conn_cb(999, mutable_info)
        # Mutate C++ struct immediately on callback thread before asyncio loop processes call_soon_threadsafe!
        mutable_info.state.name = "CONNECTED"
        await self._wait_until(lambda: self.b._active_voip_call is None)

    def test_voip_video_quality_tiers_480p_720p_1080p_and_bitrate(self):
        from bridge.voip_media import _video_bitrate_kbps

        self.assertEqual(_video_bitrate_kbps(1920, 1080), 3375)
        self.assertEqual(_video_bitrate_kbps(1080, 1920), 3375)
        self.assertEqual(_video_bitrate_kbps(1280, 720), 1500)
        self.assertEqual(_video_bitrate_kbps(640, 480), 600)

        if not ffmpeg_supports_libx264():
            return

        self.b.cfg.bridge.voip_video_codec = "h264"
        self.b._calls_video_caps = {"maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}

        # 1080p tier -> 1920x1080@24 (landscape) / 1080x1920@24 (portrait)
        self.b.cfg.bridge.voip_video_quality = "1080p"
        caps_1080 = self.b._voip_ready_video_caps()
        self.assertEqual((caps_1080["maxWidth"], caps_1080["maxHeight"], caps_1080["maxFps"]), (1920, 1080, 24))
        self.assertEqual(self.b._voip_ntg_video_dims(), (1080, 1920, 24))
        panel_1080, _ = self.b._voip_panel_view()
        self.assertIn("1080p@24fps", panel_1080)

        self.b._calls_video_caps = {"maxWidth": 1080, "maxHeight": 1920, "maxFps": 24}
        caps_1080_p = self.b._voip_ready_video_caps()
        self.assertEqual((caps_1080_p["maxWidth"], caps_1080_p["maxHeight"], caps_1080_p["maxFps"]), (1080, 1920, 24))

        # 480p tier -> clamps 1920x1080@24 down to 640x480@15
        self.b._calls_video_caps = {"maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}
        self.b.cfg.bridge.voip_video_quality = "480p"
        caps_480 = self.b._voip_ready_video_caps()
        self.assertEqual((caps_480["maxWidth"], caps_480["maxHeight"], caps_480["maxFps"]), (640, 480, 15))
        self.assertEqual(self.b._voip_ntg_video_dims(), (480, 640, 15))
        panel_480, _ = self.b._voip_panel_view()
        self.assertIn("480p@15fps", panel_480)

    async def test_ntgcalls_v3_strict_media_description_and_frame_data_constructors(self):
        """All MediaDescription and FrameData calls must satisfy ntgcalls v3 pybind11 strict signatures."""
        from unittest import mock
        from bridge.voip_media import VoipCallSession

        modules: list[tuple[str, object, FakeNTgCallsInstance]] = [("strict-fake", self.ntg_mod, self.ntg)]
        try:
            import ntgcalls as real_ntg  # type: ignore[import-not-found]
        except ImportError:
            real_ntg = None
        if real_ntg is not None:
            real_inst = FakeNTgCallsInstance()
            real_wrapped = SimpleNamespace(
                NTgCalls=lambda: real_inst,
                MediaSource=real_ntg.MediaSource,
                StreamMode=real_ntg.StreamMode,
                StreamDevice=real_ntg.StreamDevice,
                StreamStatus=real_ntg.StreamStatus,
                VideoRotation=real_ntg.VideoRotation,
                AudioDescription=real_ntg.AudioDescription,
                VideoDescription=real_ntg.VideoDescription,
                MediaDescription=real_ntg.MediaDescription,
                DhConfig=real_ntg.DhConfig,
                AuthParams=real_ntg.AuthParams,
                RTCServer=real_ntg.RTCServer,
                FrameData=real_ntg.FrameData,
                Frame=real_ntg.Frame,
                RemoteSource=real_ntg.RemoteSource,
            )
            modules.append(("real-ntgcalls", real_wrapped, real_inst))

        for label, ntg_mod, ntg_inst in modules:
            with self.subTest(binding=label):
                self.b._ntg_module_override = ntg_mod
                self.b._ntg = None
                self.b._active_voip_call = None

                # 1. Test ring: MediaDescription(microphone=..., speaker=None, camera=None, screen=None)
                ok = await self.b.start_voip_test_ring()
                self.assertTrue(ok, f"start_voip_test_ring failed under {label}")
                cap_desc = ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.CAPTURE))]
                self.assertIsNotNone(cap_desc.microphone)
                self.assertIsNone(cap_desc.speaker)
                self.assertIsNone(cap_desc.camera)
                self.assertIsNone(cap_desc.screen)

                # Test tone chime must actually send external audio frames using VideoRotation enum in FrameData
                ctx = self.b._active_voip_call
                assert ctx is not None
                with mock.patch("bridge.voip._TEST_TONE_PLAY_SECONDS", 0.05):
                    await self.b._play_test_tone_and_hangup(ctx)
                self.assertGreaterEqual(len(ntg_inst.external_frames), 1, f"test chime dropped frames under {label}")
                self.assertEqual(int(ntg_inst.external_frames[0][3].rotation), 0)

                # 2. _configure_ntg_call_streams (voice & video): PLAYBACK audio MUST bind microphone (not speaker)
                await self.b._configure_ntg_call_streams(ntg_mod, ntg_inst, 999, is_video=False)
                cap_v = ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.CAPTURE))]
                play_v = ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.PLAYBACK))]
                self.assertIsNotNone(cap_v.microphone)
                self.assertIsNone(cap_v.speaker)
                self.assertIsNone(cap_v.camera)
                self.assertIsNotNone(play_v.microphone)
                self.assertIsNone(play_v.speaker)
                self.assertIsNone(play_v.camera)

                await self.b._configure_ntg_call_streams(ntg_mod, ntg_inst, 999, is_video=True)
                cap_vid = ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.CAPTURE))]
                play_vid = ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.PLAYBACK))]
                self.assertIsNotNone(cap_vid.microphone)
                self.assertIsNotNone(play_vid.microphone)
                self.assertIsNotNone(cap_vid.camera)
                self.assertIsNotNone(play_vid.camera)

                # 3. VoipCallSession.sync_remote_camera_capture + 10ms audio / video FrameData sends
                entry = {
                    "call_id": f"cid-{label}",
                    "kind": "direct",
                    "call_type": "video",
                    "direction": "incoming",
                    "stage": "connected",
                    "terminal": False,
                    "remote_camera": True,
                }
                sess = VoipCallSession(
                    self.b,
                    entry,
                    "tok",
                    True,
                    user_id=999,
                    ntg_mod=ntg_mod,
                    ntg=ntg_inst,
                    is_video=True,
                )
                ntg_inst.external_frames.clear()
                await sess.sync_remote_camera_capture(False)
                self.assertIsNone(ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.CAPTURE))].camera)
                await sess.sync_remote_camera_capture(True)
                self.assertIsNotNone(ntg_inst.stream_sources[(999, int(ntg_mod.StreamMode.CAPTURE))].camera)

                # 20ms (640B @ 16kHz) WeChat chunk must split into two 10ms (320B) ntgcalls frames
                await sess._on_wx_audio_chunk({"pcm": b"\x00\x01" * 320})
                await sess._on_decoded_rx_video(b"\x00" * (160 * 120 * 3 // 2), 160, 120, 90)
                await sess._on_decoded_rx_video(b"\x00" * (160 * 120 * 3 // 2), 160, 120, 360)
                mic_out = [f for f in ntg_inst.external_frames if f[1] == int(ntg_mod.StreamDevice.MICROPHONE)]
                cam_out = [f for f in ntg_inst.external_frames if f[1] == int(ntg_mod.StreamDevice.CAMERA)]
                self.assertEqual(len(mic_out), 2, f"20ms audio must slice into two 10ms frames under {label}")
                self.assertEqual(len(mic_out[0][2]), 320)
                self.assertEqual(len(mic_out[1][2]), 320)
                self.assertEqual(len(cam_out), 2, f"video FrameData rejected under {label}")
                self.assertEqual(int(cam_out[0][3].rotation), 90)
                self.assertEqual(int(cam_out[1][3].rotation), 0)
                await sess.close()

    async def test_dynamic_sample_rate_reconfigures_ntg_streams_and_10ms_slicer(self):
        """When media.ready reports a different sampleRate (e.g. 24kHz), ntg CAPTURE/PLAYBACK reconfigure to match."""
        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 24000, "channels": 1, "frameMs": 20},
                        }
                    ],
                    "receiveTracks": [],
                },
            ),
        )

        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "sr-24k",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "voice",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "ownerToken": "ot-24k"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {"callId": "sr-24k", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        req_c = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c.protocol,
                )
            )
        )
        await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))
        cap_desc = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.CAPTURE))]
        play_desc = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.PLAYBACK))]
        assert cap_desc.microphone is not None and play_desc.microphone is not None
        self.assertEqual(cap_desc.microphone.sample_rate, 24000)
        self.assertEqual(play_desc.microphone.sample_rate, 24000)

        # 20ms @ 24kHz = 480 samples (960B) -> sliced into two 10ms (480B) frames for ntgcalls
        self.ntg.external_frames.clear()
        await self.media.queue.put({"type": "audio.chunk", "trackId": 2, "pcm": array.array("h", [500] * 480).tobytes()})
        await self._wait_until(lambda: len(self.ntg.external_frames) >= 2)
        self.assertEqual(len(self.ntg.external_frames[0][2]), 480)
        self.assertEqual(len(self.ntg.external_frames[1][2]), 480)

    async def test_real_ntgcalls_webrtc_p2p_bidirectional_audio_fidelity(self):
        """End-to-end localhost WebRTC P2P loopback through real ntgcalls C++ Opus engine: clean sine SNR > 20 dB."""
        import math
        import os

        try:
            import ntgcalls as real_ntg  # type: ignore[import-not-found]
        except ImportError:
            self.skipTest("ntgcalls binary not installed")

        p_bytes = bytes.fromhex(
            "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
            "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
            "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
            "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
            "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
            "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
            "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
            "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
            "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
            "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
            "15728E5A8AACAA68FFFFFFFFFFFFFFFF"
        )

        def _sine_snr_db(pcm_bytes: bytes, sample_rate: int, freq_hz: float) -> tuple[int, float]:
            samples = array.array("h")
            samples.frombytes(pcm_bytes)
            nz = [i for i, s in enumerate(samples) if abs(s) > 1000]
            if len(nz) < sample_rate // 4:
                return 0, -99.0
            start = nz[0] + sample_rate // 10
            end = min(nz[-1] - sample_rate // 10, start + sample_rate // 2)
            win = samples[start:end]
            n = len(win)
            if n < sample_rate // 5:
                return 0, -99.0

            def _proj(f: float) -> tuple[float, float, float]:
                w = 2.0 * math.pi * f / sample_rate
                cs = sum(s * math.cos(w * i) for i, s in enumerate(win)) * 2.0 / n
                sn = sum(s * math.sin(w * i) for i, s in enumerate(win)) * 2.0 / n
                return cs, sn, 0.5 * (cs * cs + sn * sn)

            best_f = max(range(100, 1501, 10), key=lambda f: _proj(float(f))[2])
            cs, sn, sig_p = _proj(freq_hz)
            w = 2.0 * math.pi * freq_hz / sample_rate
            err_p = max(
                1e-6,
                sum((s - (cs * math.cos(w * i) + sn * math.sin(w * i))) ** 2 for i, s in enumerate(win)) / n,
            )
            return best_f, 10.0 * math.log10(max(1e-6, sig_p) / err_p)

        loop = asyncio.get_running_loop()
        self.b._ntg_module_override = real_ntg
        self.b._ntg = None
        _, bridge_ntg = self.b._ensure_ntg()
        peer_ntg = real_ntg.NTgCalls()
        peer_rx_pcm = bytearray()
        connected = asyncio.Event()
        conn_tags: set[str] = set()

        bridge_ntg.on_signaling_data(
            lambda uid, data, p=peer_ntg: loop.call_soon_threadsafe(p.send_signaling_data, 2, bytes(data))
        )
        peer_ntg.on_signaling_data(
            lambda uid, data, b_ntg=bridge_ntg: loop.call_soon_threadsafe(b_ntg.send_signaling_data, 999, bytes(data))
        )

        def _note_conn(tag: str, st: object) -> None:
            if "CONNECTED" in str(getattr(st, "state", st)).upper():
                conn_tags.add(tag)
                if len(conn_tags) >= 2:
                    loop.call_soon_threadsafe(connected.set)

        bridge_ntg.on_connection_change(lambda uid, st: _note_conn("bridge", st))
        peer_ntg.on_connection_change(lambda uid, st: _note_conn("peer", st))
        peer_ntg.on_frames(lambda uid, mode, dev, frames: [peer_rx_pcm.extend(bytes(f.data)) for f in frames])

        entry = self.b._new_call_entry(
            "real-webrtc-1",
            kind="direct",
            call_type="voice",
            caller_id="wxid_alice",
            caller_name="Alice",
            thread_id="wxid_alice",
            stage="connected",
            revision=1,
        )
        entry.update(claimed_by="voip", answered_by_tg=True, answered_by_voip=True)
        ctx = {
            "mode": "incoming_offer",
            "user_id": 999,
            "wx_call_id": "real-webrtc-1",
            "entry": entry,
            "video": False,
            "accepted": True,
            "tasks": set(),
        }
        self.b._active_voip_call = ctx

        try:
            await bridge_ntg.create_p2p_call(999)
            await self.b._configure_ntg_call_streams(real_ntg, bridge_ntg, 999, is_video=False)

            await peer_ntg.create_p2p_call(2)
            peer_desc = real_ntg.AudioDescription(real_ntg.MediaSource.EXTERNAL, 48000, 1, "external", True)
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.CAPTURE, real_ntg.MediaDescription(peer_desc, None, None, None)
            )
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.PLAYBACK, real_ntg.MediaDescription(peer_desc, None, None, None)
            )

            g_a_hash = await bridge_ntg.init_exchange(999, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), None)
            g_b = await peer_ntg.init_exchange(2, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), g_a_hash)
            auth = await bridge_ntg.exchange_keys(999, g_b, 0)
            await peer_ntg.exchange_keys(2, auth.g_a_or_b, auth.key_fingerprint)

            vers = bridge_ntg.get_protocol().library_versions
            await bridge_ntg.connect_p2p(999, [], vers, True, None)
            await peer_ntg.connect_p2p(2, [], vers, True, None)
            await asyncio.wait_for(connected.wait(), timeout=5.0)

            self.b._start_voip_media_session(ctx, entry, "ot-real", True)
            await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))
            await asyncio.sleep(0.1)

            # Stream 1.1s bidirectional audio: 440Hz 40ms WXCM chunks -> Telegram, and 660Hz 48kHz -> WeChat WXCM
            wx_pos = 0
            tg_pos = 0
            t0 = loop.time()
            for step in range(28):  # 28 * 40ms = 1.12s
                wx_40ms = array.array(
                    "h",
                    [round(12000 * math.sin(2.0 * math.pi * 440.0 * (wx_pos + i) / 16000.0)) for i in range(640)],
                ).tobytes()
                wx_pos += 640
                await self.media.queue.put({"type": "audio.chunk", "trackId": 2, "pcm": wx_40ms})

                ts_ms = int(loop.time() * 1000)
                for _ in range(4):
                    tg_10ms = array.array(
                        "h",
                        [round(12000 * math.sin(2.0 * math.pi * 660.0 * (tg_pos + i) / 48000.0)) for i in range(480)],
                    ).tobytes()
                    tg_pos += 480
                    await peer_ntg.send_external_frame(
                        2,
                        real_ntg.StreamDevice.MICROPHONE,
                        tg_10ms,
                        real_ntg.FrameData(ts_ms, real_ntg.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                    )
                rem = (t0 + (step + 1) * 0.04) - loop.time()
                if rem > 0:
                    await asyncio.sleep(rem)

            await asyncio.sleep(0.25)

            down_freq, down_snr = _sine_snr_db(bytes(peer_rx_pcm), 48000, 440.0)
            self.assertEqual(down_freq, 440, f"Downlink tone scrambled to {down_freq}Hz (SNR={down_snr:.1f}dB)")
            self.assertGreater(down_snr, 20.0, f"Downlink audio noisy/garbled: SNR={down_snr:.1f}dB")

            uplink_pcm = bytearray()
            for raw_wxcm in self.media.sent_bytes:
                parsed = decode_wxcm_frame(raw_wxcm)
                if parsed and parsed["kind"] == WXCM_KIND_PCM_S16LE:
                    self.assertEqual(len(parsed["payload"]), 640)
                    uplink_pcm.extend(parsed["payload"])
            up_freq, up_snr = _sine_snr_db(bytes(uplink_pcm), 16000, 660.0)
            self.assertEqual(up_freq, 660, f"Uplink tone missing or scrambled to {up_freq}Hz (SNR={up_snr:.1f}dB)")
            self.assertGreater(up_snr, 18.0, f"Uplink audio noisy/garbled: SNR={up_snr:.1f}dB")
        finally:
            entry["terminal"] = True
            await self.b._teardown_active_voip_call(discard_tg=False)
            try:
                await peer_ntg.stop(2)
            except Exception:
                pass
            # Destroy C++ NTgCalls worker threads off the event loop so GC never stalls asyncio >1s
            peer_ref = [peer_ntg]
            peer_ntg = None
            await asyncio.to_thread(peer_ref.clear)
            if self.b._ntg is bridge_ntg:
                ntg_ref = [bridge_ntg]
                self.b._ntg = None
                bridge_ntg = None
                await asyncio.to_thread(ntg_ref.clear)

    async def test_real_ntgcalls_speech_clarity_under_main_loop_freeze_and_dtx_jitter(self):
        """Real ntgcalls WebRTC P2P + real CallsSocket WS under +90ms jitter, 440ms DTX gap, and two 180ms main-loop freezes."""
        import json
        import math
        import os
        import threading
        import time
        from aiohttp import WSMsgType, web
        from bridge.wechat import WeChatClient, encode_wxcm_frame

        try:
            import ntgcalls as real_ntg  # type: ignore[import-not-found]
        except ImportError:
            self.skipTest("ntgcalls binary not installed")

        p_bytes = bytes.fromhex(
            "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
            "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
            "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
            "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
            "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
            "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
            "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
            "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
            "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
            "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
            "15728E5A8AACAA68FFFFFFFFFFFFFFFF"
        )

        def _synth_fm_phrase(base_hz: float, mod_hz: float, rate_hz: float, dur_s: float = 0.80) -> bytes:
            sr = 16000
            total = round(sr * dur_s)
            ramp = round(sr * 0.020)
            phase = 0.0
            out = array.array("h", [0] * total)
            for i in range(total):
                t = i / sr
                inst_f = base_hz + mod_hz * math.sin(2.0 * math.pi * rate_hz * t)
                phase += 2.0 * math.pi * inst_f / sr
                env = 1.0
                if i < ramp:
                    env = 0.5 * (1.0 - math.cos(math.pi * i / ramp))
                elif total - 1 - i < ramp:
                    env = 0.5 * (1.0 - math.cos(math.pi * (total - 1 - i) / ramp))
                out[i] = round(11000.0 * env * math.sin(phase))
            return out.tobytes()

        def _zc_freq_hz(win: array.array, sr: int = 48000) -> float:
            crossings: list[float] = []
            prev = float(win[0])
            for idx in range(1, len(win)):
                cur = float(win[idx])
                if prev <= 0.0 < cur:
                    frac = -prev / max(1e-6, cur - prev)
                    crossings.append((idx - 1) + frac)
                prev = cur
            if len(crossings) < 2:
                return 0.0
            span = crossings[-1] - crossings[0]
            return ((len(crossings) - 1) * sr / span) if span > 0 else 0.0

        def _fm_trajectory_error(
            seg_wins: list[array.array], base_hz: float, mod_hz: float, rate_hz: float
        ) -> tuple[float, int]:
            # Trim 3 edge windows (60ms) on each side to exclude raised-cosine onset/offset ramps.
            # Allow up to 2 single-window (20ms) libwebrtc NetEq pitch-preserving PreemptiveExpand/Accelerate
            # buffer adaptations across an 800ms phrase under +90ms Wi-Fi jitter while still flagging any
            # garbled/noisy window (>45 Hz instantaneous pitch error) or multi-frame crush/dropout.
            core = seg_wins[3:-3] if len(seg_wins) > 8 else seg_wins
            meas = [_zc_freq_hz(w, 48000) for w in core]
            if not meas:
                return 0.0, 0
            max_adj = 2
            best_rms = 1e9
            best_bad = len(meas)
            for shift_idx in range(-75, 76):  # search [-150ms, +150ms] constant phase offset in 2ms steps
                tau = 0.060 + shift_idx * 0.002
                # DP state: (net_step_offset in [-max_adj..max_adj], used_adjustments in [0..max_adj]) -> (sum_sq, bad)
                dp: dict[tuple[int, int], tuple[float, int]] = {}
                e0 = abs(meas[0] - (base_hz + mod_hz * math.sin(2.0 * math.pi * rate_hz * tau)))
                dp[(0, 0)] = (e0 * e0, 1 if e0 > 45.0 else 0)
                for k in range(1, len(meas)):
                    nxt: dict[tuple[int, int], tuple[float, int]] = {}
                    m = meas[k]
                    for (off, used), (sq_prev, bad_prev) in dp.items():
                        for d_off, cost in ((0, 0), (-1, 1), (1, 1)):
                            u2 = used + cost
                            o2 = off + d_off
                            if u2 > max_adj or abs(o2) > max_adj:
                                continue
                            t_ref = tau + (k + o2) * 0.020
                            err = abs(m - (base_hz + mod_hz * math.sin(2.0 * math.pi * rate_hz * t_ref)))
                            cand = (sq_prev + err * err, bad_prev + (1 if err > 45.0 else 0))
                            cur = nxt.get((o2, u2))
                            if cur is None or cand[0] < cur[0]:
                                nxt[(o2, u2)] = cand
                    dp = nxt
                sq_best, bad_cnt = min(dp.values(), key=lambda item: item[0])
                rms = math.sqrt(sq_best / len(meas))
                if rms < best_rms:
                    best_rms = rms
                    best_bad = bad_cnt
            return best_rms, best_bad

        phrase1_pcm = _synth_fm_phrase(480.0, 180.0, 2.5, 0.80)
        phrase2_pcm = _synth_fm_phrase(760.0, 180.0, 3.0, 0.80)

        # External thread running mock agent-wechat WS media server + remote Telegram peer audio sender
        wx_uplink_wxcm: list[bytes] = []
        server_ready = threading.Event()
        track_started_ev = threading.Event()
        stream_done_ev = threading.Event()
        stop_wx_ev = threading.Event()
        wx_port_box: list[int] = []
        active_ws_box: list[web.WebSocketResponse] = []
        wx_loop_box: list[asyncio.AbstractEventLoop] = []

        def _wx_daemon_thread() -> None:
            wloop = asyncio.new_event_loop()
            asyncio.set_event_loop(wloop)
            wx_loop_box.append(wloop)

            async def _media_ws_handler(request: web.Request) -> web.WebSocketResponse:
                ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
                await ws.prepare(request)
                active_ws_box.append(ws)
                async for msg in ws:
                    if msg.type == WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        if data.get("type") == "media.attach":
                            await ws.send_str(
                                json.dumps(
                                    {
                                        "type": "media.ready",
                                        "protocolVersion": 4,
                                        "sendTracks": [
                                            {
                                                "media": "audio",
                                                "id": 1,
                                                "generation": 1,
                                                "direction": "send",
                                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                                            }
                                        ],
                                        "receiveTracks": [
                                            {
                                                "media": "audio",
                                                "id": 2,
                                                "generation": 1,
                                                "direction": "receive",
                                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                                            }
                                        ],
                                    }
                                )
                            )
                        elif data.get("type") == "track.start":
                            track_started_ev.set()
                    elif msg.type == WSMsgType.BINARY:
                        wx_uplink_wxcm.append(bytes(msg.data))
                return ws

            async def _serve() -> None:
                app = web.Application()
                app.router.add_get("/api/v1/accounts/{acc}/calls/{cid}/media", _media_ws_handler)
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                sockets = site._server.sockets  # type: ignore[union-attr]
                wx_port_box.append(int(sockets[0].getsockname()[1]))
                server_ready.set()
                while not stop_wx_ev.is_set():
                    await asyncio.sleep(0.02)
                for ws in list(active_ws_box):
                    if not ws.closed:
                        await ws.close()
                await runner.cleanup()

            try:
                wloop.run_until_complete(_serve())
            finally:
                wloop.close()

        wx_thread = threading.Thread(target=_wx_daemon_thread, name="test-agent-wechat-ws", daemon=True)
        wx_thread.start()
        self.assertTrue(server_ready.wait(timeout=5.0))
        wx_loop = wx_loop_box[0]

        loop = asyncio.get_running_loop()
        orig_base = self.b.wx.base
        orig_acc = self.b.wx.account
        orig_call_media = self.b.wx.call_media
        self.b.wx.base = f"http://127.0.0.1:{wx_port_box[0]}/api/v1/"
        self.b.wx.account = "acc_1"
        self.b.wx.call_media = WeChatClient.call_media.__get__(self.b.wx, WeChatClient)

        self.b._ntg_module_override = real_ntg
        self.b._ntg = None
        _, bridge_ntg = self.b._ensure_ntg()
        peer_ntg = real_ntg.NTgCalls()
        peer_rx_pcm = bytearray()
        connected = asyncio.Event()
        conn_tags: set[str] = set()

        bridge_ntg.on_signaling_data(
            lambda uid, data, p=peer_ntg: loop.call_soon_threadsafe(p.send_signaling_data, 2, bytes(data))
        )
        peer_ntg.on_signaling_data(
            lambda uid, data, b_ntg=bridge_ntg: loop.call_soon_threadsafe(b_ntg.send_signaling_data, 999, bytes(data))
        )

        def _note_conn(tag: str, st: object) -> None:
            if "CONNECTED" in str(getattr(st, "state", st)).upper():
                conn_tags.add(tag)
                if len(conn_tags) >= 2:
                    loop.call_soon_threadsafe(connected.set)

        bridge_ntg.on_connection_change(lambda uid, st: _note_conn("bridge", st))
        peer_ntg.on_connection_change(lambda uid, st: _note_conn("peer", st))
        peer_ntg.on_frames(lambda uid, mode, dev, frames: [peer_rx_pcm.extend(bytes(f.data)) for f in frames])

        entry = self.b._new_call_entry(
            "real-speech-1",
            kind="direct",
            call_type="voice",
            caller_id="wxid_alice",
            caller_name="Alice",
            thread_id="wxid_alice",
            stage="connected",
            revision=1,
        )
        entry.update(claimed_by="voip", answered_by_tg=True, answered_by_voip=True)
        ctx = {
            "mode": "incoming_offer",
            "user_id": 999,
            "wx_call_id": "real-speech-1",
            "entry": entry,
            "video": False,
            "accepted": True,
            "tasks": set(),
        }
        self.b._active_voip_call = ctx

        try:
            await bridge_ntg.create_p2p_call(999)
            await self.b._configure_ntg_call_streams(real_ntg, bridge_ntg, 999, is_video=False)

            await peer_ntg.create_p2p_call(2)
            peer_desc = real_ntg.AudioDescription(real_ntg.MediaSource.EXTERNAL, 48000, 1, "external", True)
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.CAPTURE, real_ntg.MediaDescription(peer_desc, None, None, None)
            )
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.PLAYBACK, real_ntg.MediaDescription(peer_desc, None, None, None)
            )

            g_a_hash = await bridge_ntg.init_exchange(999, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), None)
            g_b = await peer_ntg.init_exchange(2, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), g_a_hash)
            auth = await bridge_ntg.exchange_keys(999, g_b, 0)
            await peer_ntg.exchange_keys(2, auth.g_a_or_b, auth.key_fingerprint)

            vers = bridge_ntg.get_protocol().library_versions
            await bridge_ntg.connect_p2p(999, [], vers, True, None)
            await peer_ntg.connect_p2p(2, [], vers, True, None)
            await asyncio.wait_for(connected.wait(), timeout=5.0)

            self.b._start_voip_media_session(ctx, entry, "ot-speech", True)
            await asyncio.to_thread(track_started_ev.wait, 3.0)
            self.assertTrue(track_started_ev.is_set(), "VoipCallSession did not send track.start over CallsSocket")
            # Allow 5 initial 60ms Opus keepalive RTP packets so libwebrtc NetEq settles initial playout cadence
            await asyncio.sleep(0.30)
            peer_rx_pcm.clear()

            async def _external_media_workload(p_ntg=peer_ntg) -> None:
                ws = active_ws_box[0]
                t0 = wloop_now = asyncio.get_running_loop().time()
                _ = wloop_now
                # Build FIFO TCP arrival schedule for Phrase 1 (0..800ms), 440ms DTX gap, Phrase 2 (1240..2040ms)
                jitter_p1 = {5: 0.075, 6: 0.045, 12: 0.085, 13: 0.050, 17: 0.035}
                jitter_p2 = {2: 0.040, 6: 0.090, 7: 0.055, 14: 0.070}
                schedule: list[tuple[float, int, int, bytes]] = []
                last_send = 0.0
                seq = 0
                for idx in range(20):
                    ideal = idx * 0.040
                    send_at = max(last_send, ideal + jitter_p1.get(idx, 0.0))
                    last_send = send_at
                    seq += 1
                    chunk = phrase1_pcm[idx * 1280:(idx + 1) * 1280]
                    schedule.append((send_at, seq, idx * 40_000, chunk))
                base_p2 = 0.800 + 0.440  # 440ms DTX silence gap with zero WeChat packets
                for idx in range(20):
                    ideal = base_p2 + idx * 0.040
                    send_at = max(last_send, ideal + jitter_p2.get(idx, 0.0))
                    last_send = send_at
                    seq += 1
                    chunk = phrase2_pcm[idx * 1280:(idx + 1) * 1280]
                    schedule.append((send_at, seq, 1_240_000 + idx * 40_000, chunk))

                async def _send_wx_downlink() -> None:
                    rloop = asyncio.get_running_loop()
                    for send_off, s_no, ts_us, pcm_chunk in schedule:
                        rem = (t0 + send_off) - rloop.time()
                        if rem > 0:
                            await asyncio.sleep(rem)
                        frame = encode_wxcm_frame(
                            2, 1, pcm_chunk, kind=WXCM_KIND_PCM_S16LE, sequence=s_no, timestamp_micros=ts_us
                        )
                        await ws.send_bytes(frame)

                async def _send_tg_uplink() -> None:
                    rloop = asyncio.get_running_loop()
                    tg_pos = 0
                    for step in range(108):  # 2.16s of 48kHz speech: 60ms vowels (11000) + 60ms consonants (240)
                        amp = 240.0 if (step % 6 >= 3) else 11000.0
                        ts_ms = int(rloop.time() * 1000)
                        for _ in range(2):
                            tg_10ms = array.array(
                                "h",
                                [
                                    round(amp * math.sin(2.0 * math.pi * 660.0 * (tg_pos + i) / 48000.0))
                                    for i in range(480)
                                ],
                            ).tobytes()
                            tg_pos += 480
                            await p_ntg.send_external_frame(
                                2,
                                real_ntg.StreamDevice.MICROPHONE,
                                tg_10ms,
                                real_ntg.FrameData(ts_ms, real_ntg.VideoRotation.VIDEO_ROTATION_0, 0, 0),
                            )
                        rem = (t0 + (step + 1) * 0.020) - rloop.time()
                        if rem > 0:
                            await asyncio.sleep(rem)

                await asyncio.gather(_send_wx_downlink(), _send_tg_uplink())
                stream_done_ev.set()

            asyncio.run_coroutine_threadsafe(_external_media_workload(), wx_loop)

            # Block the Bridge's main asyncio event loop TWICE for 180ms (simulating SQLite WAL commit / heavy batch)
            await asyncio.sleep(0.32)
            prev_slow = loop.slow_callback_duration
            loop.slow_callback_duration = 0.5
            try:
                time.sleep(0.180)
                await asyncio.sleep(0.95)
                time.sleep(0.180)
                await asyncio.sleep(0)
            finally:
                loop.slow_callback_duration = prev_slow

            await asyncio.to_thread(stream_done_ev.wait, 6.0)
            self.assertTrue(stream_done_ev.is_set())
            await asyncio.sleep(0.45)

            # 1) Downlink clarity: segment received 48kHz audio into 20ms (960-sample) windows
            rx_samples = array.array("h")
            rx_samples.frombytes(bytes(peer_rx_pcm[: len(peer_rx_pcm) & ~1]))
            win_n = 960
            wins = [rx_samples[i : i + win_n] for i in range(0, len(rx_samples) - win_n + 1, win_n)]
            active_flags = [
                math.sqrt(sum(float(s) * float(s) for s in w) / win_n) > 1800.0
                for w in wins
            ]
            # Bridge single-window micro-dips (<=20ms) inside an active phrase
            smoothed = list(active_flags)
            for idx in range(1, len(smoothed) - 1):
                if not smoothed[idx] and smoothed[idx - 1] and smoothed[idx + 1]:
                    smoothed[idx] = True

            segments: list[list[array.array]] = []
            cur_seg: list[array.array] = []
            for flag, w in zip(smoothed, wins, strict=True):
                if flag:
                    cur_seg.append(w)
                elif cur_seg:
                    if len(cur_seg) >= 5:
                        segments.append(cur_seg)
                    cur_seg = []
            if len(cur_seg) >= 5:
                segments.append(cur_seg)

            self.assertEqual(
                len(segments),
                2,
                f"Expected 2 intact speech phrases, got {len(segments)} segments "
                f"(lengths={[len(s) * 20 for s in segments]}ms)",
            )
            p1_ms = len(segments[0]) * 20
            p2_ms = len(segments[1]) * 20
            self.assertTrue(
                720 <= p1_ms <= 900,
                f"Phrase 1 duration {p1_ms}ms distorted by dropouts or NetEq PLC static tail (expected 720..900ms)",
            )
            self.assertTrue(
                720 <= p2_ms <= 900,
                f"Phrase 2 duration {p2_ms}ms distorted by dropouts or NetEq PLC static tail (expected 720..900ms)",
            )

            rms1, bad1 = _fm_trajectory_error(segments[0], 480.0, 180.0, 2.5)
            rms2, bad2 = _fm_trajectory_error(segments[1], 760.0, 180.0, 3.0)
            self.assertEqual(bad1, 0, f"Phrase 1 had {bad1} time-crushed/garbled 20ms frames (RMS err={rms1:.1f}Hz)")
            self.assertLess(rms1, 25.0, f"Phrase 1 FM speech trajectory distorted: RMS err={rms1:.1f}Hz")
            self.assertEqual(bad2, 0, f"Phrase 2 had {bad2} time-crushed/garbled 20ms frames (RMS err={rms2:.1f}Hz)")
            self.assertLess(rms2, 25.0, f"Phrase 2 FM speech trajectory distorted: RMS err={rms2:.1f}Hz")

            # 2) Uplink clarity: continuous 20ms WXCM frames including quiet consonants survived both 180ms freezes
            up_payloads: list[bytes] = []
            for raw_wxcm in wx_uplink_wxcm:
                parsed = decode_wxcm_frame(raw_wxcm)
                if parsed and parsed["kind"] == WXCM_KIND_PCM_S16LE:
                    self.assertEqual(len(parsed["payload"]), 640)
                    up_payloads.append(parsed["payload"])
            self.assertGreaterEqual(
                len(up_payloads),
                95,
                f"Uplink lost frames during main-loop freeze: only {len(up_payloads)}/108 20ms chunks arrived",
            )
            quiet_consonants = [p for p in up_payloads if 60 <= pcm_peak(p) < 400]
            self.assertGreaterEqual(
                len(quiet_consonants),
                20,
                f"Quiet uplink consonants falsely trimmed after main-loop freezes: only {len(quiet_consonants)} survived",
            )
        finally:
            entry["terminal"] = True
            await self.b._teardown_active_voip_call(discard_tg=False)
            self.b.wx.base = orig_base
            self.b.wx.account = orig_acc
            self.b.wx.call_media = orig_call_media
            stop_wx_ev.set()
            try:
                await peer_ntg.stop(2)
            except Exception:
                pass
            peer_ref = [peer_ntg]
            peer_ntg = None
            await asyncio.to_thread(peer_ref.clear)
            if self.b._ntg is bridge_ntg:
                ntg_ref = [bridge_ntg]
                self.b._ntg = None
                bridge_ntg = None
                await asyncio.to_thread(ntg_ref.clear)
            await asyncio.to_thread(wx_thread.join, 3.0)

    async def test_portrait_video_aspect_preservation_both_directions(self):
        """Regression test for VoIP 1v1 portrait video distortion (WeChat 3.16x wide stretch & TG 4-sided black bars)."""
        from bridge.wechat import WXCM_KIND_H265
        from bridge.voip_media import parse_annexb_sps_size

        ffmpeg = find_ffmpeg()
        self.assertIsNotNone(ffmpeg)
        if not ffmpeg_supports_libx264(ffmpeg):
            self.skipTest("ffmpeg lacks libx264")

        # --- Part A (WeChat -> Telegram): landscape coded 320x180 + FLAG_ROTATE_90 against portrait (180x320) decoder
        # must output unpadded (320, 180, rot=90) full-bleed frames (never windowboxed 180x320 with black bars),
        # handle mid-call SPS resolution changes (160x120 -> 320x180 -> 640x360 clamped to 320x180),
        # and decode split standalone SPS/PPS (flags=0x02) + bare IDR (flags=0x01).
        async def _encode_h264_seq(w: int, h: int, luma: int = 210) -> list[tuple[int, bytes]]:
            pkts: list[tuple[int, bytes]] = []
            enc = FFmpegVideoEncoder(
                codec="h264",
                max_width=max(w, h),
                max_height=min(w, h),
                max_fps=15,
                on_packet=lambda _k, fl, p: self._append_async(pkts, (fl, p)),
                ffmpeg_path=ffmpeg,
            )
            try:
                frame = (bytes([luma]) * (w * h)) + (b"\x80" * (w * h // 2))
                for _ in range(4):
                    await enc.push_i420(frame, w, h, rotation_deg=90)
                    await asyncio.sleep(0.06)
                await self._wait_until(lambda: len(pkts) >= 3, timeout=4.0)
                return pkts
            finally:
                await enc.close()

        seq_320x180 = await _encode_h264_seq(320, 180, luma=210)
        seq_160x120 = await _encode_h264_seq(160, 120, luma=190)
        seq_640x360 = await _encode_h264_seq(640, 360, luma=200)
        au_320x180 = seq_320x180[0][1]
        au_160x120 = seq_160x120[0][1]
        au_640x360 = seq_640x360[0][1]
        self.assertEqual(parse_annexb_sps_size(WXCM_KIND_H264, au_320x180), (320, 180))
        self.assertEqual(parse_annexb_sps_size(WXCM_KIND_H264, au_160x120), (160, 120))
        self.assertEqual(parse_annexb_sps_size(WXCM_KIND_H264, au_640x360), (640, 360))

        # Verify HEVC SPS parser on real ITU-T H.265 Main Profile 1280x720 SPS NALU
        hevc_sps_1280x720 = (
            b"\x00\x00\x00\x01"
            b"\x42\x01\x01\x01\x60\x00\x00\x03\x00\x90\x00\x00\x03\x00\x00\x03\x00\x5d\xa0\x02\x80\x80\x2d\x16\x59"
        )
        self.assertEqual(parse_annexb_sps_size(WXCM_KIND_H265, hevc_sps_1280x720), (1280, 720))

        rx_frames: list[tuple[bytes, int, int, int]] = []
        dec = FFmpegVideoDecoder(
            out_width=180,
            out_height=320,
            on_frame=lambda raw, w, h, r: self._append_async(rx_frames, (raw, w, h, r)),
            ffmpeg_path=ffmpeg,
        )
        try:
            # 1) 320x180 + FLAG_ROTATE_90 -> unpadded (320, 180, 90), bright edge pixels (no Y=16 black bars)
            for fl, au in seq_320x180:
                await dec.push_packet(WXCM_KIND_H264, (fl & 0x01) | 0x04, au)
            await self._wait_until(lambda: len(rx_frames) >= 1, timeout=4.0)
            raw0, w0, h0, rot0 = rx_frames[-1]
            self.assertEqual((w0, h0, rot0), (320, 180, 90))
            # Check top-row center and bottom-row center luma: must be ~210 (bright), never 16 (BT.601 black pad)
            self.assertGreater(raw0[160], 170)
            self.assertGreater(raw0[(180 - 1) * 320 + 160], 170)

            # 2) Mid-call SPS change to 160x120 (4:3) + rot=0 -> restarts cleanly at (160, 120, 0)
            prev_n = len(rx_frames)
            for fl, au in seq_160x120:
                await dec.push_packet(WXCM_KIND_H264, fl & 0x01, au)
            await self._wait_until(lambda: any((f[1], f[2]) == (160, 120) for f in rx_frames[prev_n:]), timeout=4.0)
            f_43 = next(f for f in rx_frames[prev_n:] if (f[1], f[2]) == (160, 120))
            self.assertEqual(f_43[3], 0)

            # 3) Oversized 640x360 + rot=90 clamped proportionally to (320, 180, 90) within (180, 320) bounds
            prev_n = len(rx_frames)
            for fl, au in seq_640x360:
                await dec.push_packet(WXCM_KIND_H264, (fl & 0x01) | 0x04, au)
            await self._wait_until(lambda: len(rx_frames) > prev_n and (rx_frames[-1][1], rx_frames[-1][2]) == (320, 180), timeout=4.0)
            self.assertEqual(rx_frames[-1][3], 90)

            # 4) JPEG with rotation flag 0x04 (90 deg) and 120x160 portrait inside (180, 320) -> unpadded (120, 160, 90)
            prev_n = len(rx_frames)
            jpg_120x160 = _make_jpeg_bytes(120, 160)
            await dec.push_packet(WXCM_KIND_JPEG, 0x04, jpg_120x160)
            await self._wait_until(lambda: len(rx_frames) > prev_n, timeout=3.0)
            self.assertEqual(rx_frames[-1][1:], (120, 160, 90))
        finally:
            await dec.close()

        # 5) Split standalone SPS/PPS config packet (flags=0x02, no VCL) followed by bare IDR (flags=0x01, no SPS/PPS)
        idr_idx = au_160x120.find(b"\x00\x00\x00\x01\x65")
        if idr_idx < 0:
            idr_idx = au_160x120.find(b"\x00\x00\x01\x65")
        self.assertGreater(idr_idx, 0)
        cfg_only = au_160x120[:idr_idx]
        bare_idr = au_160x120[idr_idx:]
        split_rx: list[tuple[int, int, int]] = []
        dec_split = FFmpegVideoDecoder(
            out_width=180,
            out_height=320,
            on_frame=lambda _raw, w, h, r: self._append_async(split_rx, (w, h, r)),
            ffmpeg_path=ffmpeg,
        )
        try:
            await dec_split.push_packet(WXCM_KIND_H264, 0x02, cfg_only)
            await dec_split.push_packet(WXCM_KIND_H264, 0x05, bare_idr)
            for fl, au in seq_160x120[1:]:
                await dec_split.push_packet(WXCM_KIND_H264, (fl & 0x01) | 0x04, au)
            await self._wait_until(lambda: len(split_rx) >= 1, timeout=4.0)
            self.assertEqual(split_rx[0], (160, 120, 90))
        finally:
            await dec_split.close()

        # --- Part B (Telegram -> WeChat): PLAYBACK.camera must use 0x0 auto-resolution (including after 24kHz audio
        # reconfigure) so ntgcalls VideoReceiver never squashes a 320x180 landscape mobile sensor frame (rot=90)
        # into 720x1280 before encoding (which caused the 3.16x horizontal face stretch on WeChat).
        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 24000, "channels": 1, "frameMs": 20},
                        },
                        {
                            "media": "video",
                            "id": 65537,
                            "generation": 1,
                            "direction": "send",
                            "active": True,
                            "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1280, "maxHeight": 720, "maxFps": 20},
                        },
                    ],
                    "receiveTracks": [
                        {
                            "media": "video",
                            "id": 65538,
                            "generation": 1,
                            "direction": "receive",
                            "active": True,
                            "format": {"codec": "h264", "mode": "passthrough", "maxWidth": 1280, "maxHeight": 720, "maxFps": 20},
                        }
                    ],
                },
            ),
        )

        async def on_cmd(cmd: dict):
            if cmd["type"] == "call.answer":
                asyncio.create_task(
                    self.b.handle_call_event(
                        {
                            "type": "call.state",
                            "call": {
                                "callId": "vid-aspect-1",
                                "revision": 2,
                                "kind": "direct",
                                "callType": "video",
                                "direction": "incoming",
                                "state": "connected",
                                "ownedByThisClient": True,
                            },
                        }
                    )
                )
                return {"type": "command.result", "status": "accepted", "ownerToken": "ot-va1"}
            return {"type": "command.result", "status": "accepted"}

        self.sock.on_command = on_cmd
        self.media.sent_bytes.clear()
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {
                    "callId": "vid-aspect-1",
                    "revision": 1,
                    "kind": "direct",
                    "callType": "video",
                    "callerId": "wxid_alice",
                },
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        play_init = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.PLAYBACK))]
        assert play_init.camera is not None
        self.assertEqual((play_init.camera.width, play_init.camera.height), (0, 0))

        req_c = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
        await self.voip_client.fire_raw(
            types.UpdatePhoneCall(
                phone_call=types.PhoneCallAccepted(
                    id=self.b._active_voip_call["tg_call_id"],
                    access_hash=888000111,
                    date=1700000000,
                    admin_id=777,
                    participant_id=999,
                    g_b=b"\xcc" * 256,
                    protocol=req_c.protocol,
                )
            )
        )
        await self._wait_until(
            lambda: len([s for s in self.media.sent if s.get("type") == "track.start"]) >= 2
        )
        # Even after 24kHz audio rate reconfigure, PLAYBACK.camera must remain 0x0 auto-resolution
        play_after = self.ntg.stream_sources[(999, int(self.ntg_mod.StreamMode.PLAYBACK))]
        assert play_after.camera is not None
        self.assertEqual((play_after.camera.width, play_after.camera.height), (0, 0))

        # Telegram mobile sends 320x180 landscape buffer + VIDEO_ROTATION_90 (portrait selfie)
        tg_cam_320x180 = _make_i420_quadrant_frame(320, 180)
        for idx in range(3):
            self.ntg.emit_remote_frames(
                999,
                self.ntg_mod.StreamDevice.CAMERA,
                [
                    self.ntg_mod.Frame(
                        ssrc=55,
                        data=tg_cam_320x180,
                        frame_data=self.ntg_mod.FrameData(
                            2000 + idx * 50,
                            self.ntg_mod.VideoRotation.VIDEO_ROTATION_90,
                            320,
                            180,
                        ),
                    )
                ],
            )
            await asyncio.sleep(0.06)

        await self._wait_until(
            lambda: any((decode_wxcm_frame(b) or {}).get("kind") == WXCM_KIND_H264 for b in self.media.sent_bytes),
            timeout=4.0,
        )
        tx_h264 = next(
            decode_wxcm_frame(b)
            for b in self.media.sent_bytes
            if (decode_wxcm_frame(b) or {}).get("kind") == WXCM_KIND_H264
        )
        assert tx_h264 is not None
        self.assertEqual(tx_h264["flags"] & 0x0C, 0x04)  # FLAG_ROTATE_90 -> WeChat rotates +90 CW to 180x320 (9:16)
        self.assertEqual(parse_annexb_sps_size(WXCM_KIND_H264, tx_h264["payload"]), (320, 180))

    async def test_post_call_profile_restore_cooldown_restart_recovery_and_disable_switch(self):
        from bridge import voip as voip_mod

        orig_prof = (self.voip_client.me.first_name, self.voip_client.me.last_name or "")
        self.assertTrue(bool(orig_prof[0]))
        self.assertEqual(self.b._voip_orig_profile, orig_prof)

        # 1) Immediate post-call restore when the 20s rename cooldown has already elapsed during the call
        await self.b.handle_call_event(
            {
                "type": "call.offered",
                "offer": {"callId": "rest-1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
            }
        )
        await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
        self.assertEqual((self.voip_client.me.first_name, self.voip_client.me.last_name), ("📞 Alice", "微信来电"))
        self.assertTrue(self.b._voip_profile_dirty)
        self.assertEqual(self.b.store.get("voip_profile_dirty"), "1")

        # Simulate call lasting longer than the 20s profile cooldown
        self.b._last_voip_profile_at -= 25.0
        await self.b.handle_call_event(
            {
                "type": "call.state",
                "call": {
                    "callId": "rest-1",
                    "revision": 2,
                    "kind": "direct",
                    "callType": "voice",
                    "direction": "incoming",
                    "state": "ended",
                    "ownedByThisClient": False,
                },
            }
        )
        await self._wait_until(
            lambda: (self.voip_client.me.first_name, self.voip_client.me.last_name) == orig_prof
        )
        self.assertFalse(self.b._voip_profile_dirty)
        self.assertEqual(self.b.store.get("voip_profile_dirty"), "")

        # 2) Short call (< cooldown) defers restore until cooldown expires
        old_interval = voip_mod._PROFILE_MIN_INTERVAL_SECONDS
        voip_mod._PROFILE_MIN_INTERVAL_SECONDS = 0.08
        try:
            self.b._last_voip_profile_at = -1e9
            await self.b.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {"callId": "rest-2", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"},
                }
            )
            await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
            self.assertEqual((self.voip_client.me.first_name, self.voip_client.me.last_name), ("📞 Contact wxid_bob", "微信来电"))

            # End immediately (< 80ms cooldown) -> deferred restore task scheduled, profile not restored yet
            await self.b.handle_call_event(
                {
                    "type": "call.state",
                    "call": {
                        "callId": "rest-2",
                        "revision": 2,
                        "kind": "direct",
                        "callType": "voice",
                        "direction": "incoming",
                        "state": "ended",
                        "ownedByThisClient": False,
                    },
                }
            )
            self.assertIsNotNone(self.b._voip_restore_task)
            self.assertEqual((self.voip_client.me.first_name, self.voip_client.me.last_name), ("📞 Contact wxid_bob", "微信来电"))

            # Wait past the 80ms cooldown while idle -> automatically restores back to original name
            await self._wait_until(
                lambda: (self.voip_client.me.first_name, self.voip_client.me.last_name) == orig_prof
            )
            self.assertFalse(self.b._voip_profile_dirty)

            # 3) VOIP_RESTORE_NAME=false disables post-call restore
            self.b.cfg.bridge.voip_restore_name = False
            self.b._last_voip_profile_at = -1e9
            await self.b.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {"callId": "rest-3", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
                }
            )
            await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
            self.assertEqual((self.voip_client.me.first_name, self.voip_client.me.last_name), ("📞 Alice", "微信来电"))
            await self.b.handle_call_event(
                {
                    "type": "call.state",
                    "call": {
                        "callId": "rest-3",
                        "revision": 2,
                        "kind": "direct",
                        "callType": "voice",
                        "direction": "incoming",
                        "state": "ended",
                        "ownedByThisClient": False,
                    },
                }
            )
            await asyncio.sleep(0.12)
            self.assertIsNone(self.b._voip_restore_task)
            self.assertEqual((self.voip_client.me.first_name, self.voip_client.me.last_name), ("📞 Alice", "微信来电"))
            self.assertEqual(self.b.store.get("voip_profile_dirty"), "1")

            # 4) Restart recovery: re-activating with voip_restore_name=True while Telegram profile is still dirty
            # preserves the saved original name and restores it automatically
            self.b.cfg.bridge.voip_restore_name = True
            self.b._voip_orig_profile = None
            await self.b._activate_authorized_voip(notify_chat=None)
            self.assertEqual(self.b._voip_orig_profile, orig_prof)
            await self._wait_until(
                lambda: (self.voip_client.me.first_name, self.voip_client.me.last_name) == orig_prof
            )
            self.assertEqual(self.b.store.get("voip_profile_dirty"), "")
        finally:
            voip_mod._PROFILE_MIN_INTERVAL_SECONDS = old_interval

    async def test_bidirectional_av_timestamp_and_lipsync_alignment(self):
        """Uplink WXCM A/V timestamps stay aligned across ring/encode/mute; downlink paces video to audio lip-sync."""
        import math
        import os
        import time
        from bridge.voip_media import VoipCallSession

        # --- Part A (Uplink TG -> Bridge -> WeChat): shared monotonic A/V clock across 18s outgoing ring,
        # 40ms FFmpeg video encoding latency, and 6s microphone mute/unmute gap.
        entry_up = {
            "call_id": "av-up-1",
            "kind": "direct",
            "call_type": "video",
            "direction": "outgoing",
            "stage": "connected",
            "terminal": False,
            "remote_camera": True,
        }
        up_media = _FakeMediaSocket()
        sess_up = VoipCallSession(
            self.b,
            entry_up,
            "tok-av",
            True,
            user_id=999,
            ntg_mod=self.ntg_mod,
            ntg=self.ntg,
            is_video=True,
            video_codec="jpeg",
        )
        # Simulate session created 18.0s earlier when outgoing call started ringing
        sess_up._vtx_started_at -= 18.0
        sess_up.media = up_media
        sess_up.send_track = 1
        sess_up.send_gen = 1
        sess_up.video_send_track = 65537
        sess_up.video_send_gen = 1
        sess_up.video_send_active = True
        sess_up._tx_audio_task = asyncio.create_task(sess_up._tx_audio_loop())
        try:
            await sess_up._start_send()
            await sess_up._start_video_send()

            pcm_10ms = array.array("h", [3000] * 160).tobytes()
            sess_up.enqueue_ntg_frames(
                self.ntg_mod.StreamDevice.MICROPHONE,
                [(pcm_10ms, 0, 0, 0), (pcm_10ms, 0, 0, 0)],
            )
            await self._wait_until(lambda: len(up_media.sent_bytes) >= 1)
            await asyncio.sleep(0.030)
            await sess_up._on_encoded_tx_video(WXCM_KIND_JPEG, 0, b"\xff\xd8\xff\xd9")

            wx_a1 = decode_wxcm_frame(up_media.sent_bytes[0])
            wx_v1 = decode_wxcm_frame(up_media.sent_bytes[1])
            assert wx_a1 is not None and wx_v1 is not None
            self.assertLessEqual(
                abs(wx_v1["timestampMicros"] - wx_a1["timestampMicros"]),
                80_000,
                f"Uplink A/V WXCM timestamps diverged after 18s ring: audio={wx_a1['timestampMicros']}us "
                f"vs video={wx_v1['timestampMicros']}us",
            )

            # Simulate 0.35s microphone mute while camera keeps streaming, then unmute
            sess_up.muted = True
            await asyncio.sleep(0.35)
            sess_up.muted = False
            up_media.sent_bytes.clear()
            sess_up.enqueue_ntg_frames(
                self.ntg_mod.StreamDevice.MICROPHONE,
                [(pcm_10ms, 0, 0, 0), (pcm_10ms, 0, 0, 0)],
            )
            await self._wait_until(lambda: len(up_media.sent_bytes) >= 1)
            await sess_up._on_encoded_tx_video(WXCM_KIND_JPEG, 0, b"\xff\xd8\xff\xd9")
            wx_a2 = decode_wxcm_frame(up_media.sent_bytes[0])
            wx_v2 = decode_wxcm_frame(up_media.sent_bytes[1])
            assert wx_a2 is not None and wx_v2 is not None
            self.assertLessEqual(
                abs(wx_v2["timestampMicros"] - wx_a2["timestampMicros"]),
                60_000,
                f"Uplink audio WXCM timestamp lagged behind video after mute gap: "
                f"audio={wx_a2['timestampMicros']}us vs video={wx_v2['timestampMicros']}us",
            )

            # Pre-encode capture timestamp recorded by FFmpegVideoEncoder is used instead of post-encode wall time
            origin = sess_up._ensure_av_tx_origin()
            sess_up._video_encoder = SimpleNamespace(last_packet_capture_at=origin + 1.000, force_keyframe=lambda: None)  # type: ignore[assignment]
            up_media.sent_bytes.clear()
            await sess_up._on_encoded_tx_video(WXCM_KIND_JPEG, 0, b"\xff\xd8\xff\xd9")
            wx_v_cap = decode_wxcm_frame(up_media.sent_bytes[0])
            assert wx_v_cap is not None
            self.assertEqual(wx_v_cap["timestampMicros"], 1_000_000)
            sess_up._video_encoder = None
        finally:
            await sess_up.close()

        # --- Part B (Downlink WeChat -> Bridge -> real ntgcalls WebRTC P2P -> Telegram):
        # Simultaneous WeChat speech onset + bright video frame at timestampMicros=200_000 must arrive at
        # Telegram's WebRTC receiver within <85ms lip-sync skew (not video leading audio by ~180-220ms),
        # while an already-late video frame (timestampMicros behind audio) is delivered with 0 extra delay.
        try:
            import ntgcalls as real_ntg  # type: ignore[import-not-found]
        except ImportError:
            self.skipTest("ntgcalls binary not installed")

        p_bytes = bytes.fromhex(
            "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
            "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
            "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
            "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
            "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
            "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
            "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
            "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
            "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
            "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
            "15728E5A8AACAA68FFFFFFFFFFFFFFFF"
        )
        dark_jpg = _make_jpeg_bytes(160, 120, color=(20, 20, 20))
        bright_jpg = _make_jpeg_bytes(160, 120, color=(240, 240, 240))

        loop = asyncio.get_running_loop()
        self.b._ntg_module_override = real_ntg
        self.b._ntg = None
        _, bridge_ntg = self.b._ensure_ntg()
        peer_ntg = real_ntg.NTgCalls()
        connected = asyncio.Event()
        conn_tags: set[str] = set()
        audio_onset_at: list[float] = []
        bright_video_at: list[float] = []

        bridge_ntg.on_signaling_data(
            lambda uid, data, p=peer_ntg: loop.call_soon_threadsafe(p.send_signaling_data, 2, bytes(data))
        )
        peer_ntg.on_signaling_data(
            lambda uid, data, b_ntg=bridge_ntg: loop.call_soon_threadsafe(b_ntg.send_signaling_data, 999, bytes(data))
        )

        def _note_conn(tag: str, st: object) -> None:
            if "CONNECTED" in str(getattr(st, "state", st)).upper():
                conn_tags.add(tag)
                if len(conn_tags) >= 2:
                    loop.call_soon_threadsafe(connected.set)

        def _on_peer_frames(uid: int, mode: int, dev: int, frames: object) -> None:
            now_pc = time.perf_counter()
            for f in frames:  # type: ignore[attr-defined]
                raw = bytes(f.data)
                if int(dev) == int(real_ntg.StreamDevice.MICROPHONE):
                    if not audio_onset_at and pcm_peak(raw) > 2000:
                        audio_onset_at.append(now_pc)
                elif int(dev) == int(real_ntg.StreamDevice.CAMERA):
                    y_mean = sum(raw[: 160 * 120 : 64]) / ((160 * 120) // 64)
                    if not bright_video_at and y_mean > 150.0:
                        bright_video_at.append(now_pc)

        bridge_ntg.on_connection_change(lambda uid, st: _note_conn("bridge", st))
        peer_ntg.on_connection_change(lambda uid, st: _note_conn("peer", st))
        peer_ntg.on_frames(_on_peer_frames)

        entry_dn = self.b._new_call_entry(
            "real-avsync-1",
            kind="direct",
            call_type="video",
            caller_id="wxid_alice",
            caller_name="Alice",
            thread_id="wxid_alice",
            stage="connected",
            revision=1,
        )
        entry_dn.update(claimed_by="voip", answered_by_tg=True, answered_by_voip=True)
        ctx = {
            "mode": "incoming_offer",
            "user_id": 999,
            "wx_call_id": "real-avsync-1",
            "entry": entry_dn,
            "video": True,
            "accepted": True,
            "tasks": set(),
        }
        self.b._active_voip_call = ctx

        try:
            await bridge_ntg.create_p2p_call(999)
            await self.b._configure_ntg_call_streams(real_ntg, bridge_ntg, 999, is_video=True)
            await peer_ntg.create_p2p_call(2)
            p_mic = real_ntg.AudioDescription(real_ntg.MediaSource.EXTERNAL, 48000, 1, "external", True)
            p_cam_cap = real_ntg.VideoDescription(real_ntg.MediaSource.EXTERNAL, 320, 240, 15, "external", True)
            p_cam_play = real_ntg.VideoDescription(real_ntg.MediaSource.EXTERNAL, 0, 0, 0, "external", True)
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.CAPTURE, real_ntg.MediaDescription(p_mic, None, p_cam_cap, None)
            )
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.PLAYBACK, real_ntg.MediaDescription(p_mic, None, p_cam_play, None)
            )

            ga_h = await bridge_ntg.init_exchange(999, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), None)
            gb = await peer_ntg.init_exchange(2, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), ga_h)
            auth = await bridge_ntg.exchange_keys(999, gb, 0)
            await peer_ntg.exchange_keys(2, auth.g_a_or_b, auth.key_fingerprint)
            vers = bridge_ntg.get_protocol().library_versions
            await bridge_ntg.connect_p2p(999, [], vers, True, None)
            await peer_ntg.connect_p2p(2, [], vers, True, None)
            await asyncio.wait_for(connected.wait(), timeout=5.0)

            self.b.cfg.bridge.voip_video_codec = "jpeg"
            self.b._start_voip_media_session(ctx, entry_dn, "ot-avsync", True)
            await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))
            await asyncio.sleep(0.10)

            # Prime 200ms of silent audio + dark video (t_wx = 0..160_000us) so jitter buffer is active & warm
            silent_40ms = b"\x00\x00" * 640
            for step in range(5):
                ts_u = step * 40_000
                await self.media.queue.put(
                    {"type": "audio.chunk", "trackId": 2, "sequence": step + 1, "timestampMicros": ts_u, "pcm": silent_40ms}
                )
                await self.media.queue.put(
                    {"type": "video.frame", "trackId": 65538, "kind": WXCM_KIND_JPEG, "flags": 0, "timestampMicros": ts_u, "payload": dark_jpg}
                )
                await asyncio.sleep(0.040)

            # At t_wx = 200_000us, speaker opens mouth (bright frame) & voices 440Hz tone simultaneously
            tone_pos = 0
            for step in range(5, 11):
                ts_u = step * 40_000
                tone_40ms = array.array(
                    "h",
                    [round(12000 * math.sin(2.0 * math.pi * 440.0 * (tone_pos + i) / 16000.0)) for i in range(640)],
                ).tobytes()
                tone_pos += 640
                await self.media.queue.put(
                    {"type": "audio.chunk", "trackId": 2, "sequence": step + 1, "timestampMicros": ts_u, "pcm": tone_40ms}
                )
                await self.media.queue.put(
                    {"type": "video.frame", "trackId": 65538, "kind": WXCM_KIND_JPEG, "flags": 0, "timestampMicros": ts_u, "payload": bright_jpg}
                )
                await asyncio.sleep(0.040)

            await self._wait_until(lambda: bool(audio_onset_at and bright_video_at), timeout=2.0)
            av_skew_ms = (audio_onset_at[0] - bright_video_at[0]) * 1000.0
            self.assertLessEqual(
                abs(av_skew_ms),
                85.0,
                f"Downlink video and audio arrived out of lip-sync at Telegram receiver: skew={av_skew_ms:+.1f}ms",
            )

            # Already-late video frame (timestampMicros 120ms behind current audio playout) adds 0 extra delay
            sess_dn = ctx["media_session"]
            assert sess_dn._video_decoder is not None
            sess_dn._video_decoder.last_frame_timing = (50_000, time.monotonic())
            self.assertEqual(sess_dn._compute_rx_video_sync_delay_s(time.monotonic()), 0.0)
        finally:
            entry_dn["terminal"] = True
            await self.b._teardown_active_voip_call(discard_tg=False)
            try:
                await peer_ntg.stop(2)
            except Exception:
                pass
            peer_ref = [peer_ntg]
            peer_ntg = None
            await asyncio.to_thread(peer_ref.clear)
            if self.b._ntg is bridge_ntg:
                ntg_ref = [bridge_ntg]
                self.b._ntg = None
                bridge_ntg = None
                await asyncio.to_thread(ntg_ref.clear)

    async def test_real_ntgcalls_group_video_mosaic_1up_2up_4up_and_back(self):
        """Real ntgcalls 3.0.7 WebRTC P2P conference video: 1-up -> 2-up split -> 4-up 2x2 grid -> 1-up."""
        import os

        try:
            import ntgcalls as real_ntg  # type: ignore[import-not-found]
        except ImportError:
            self.skipTest("ntgcalls binary not installed")

        p_bytes = bytes.fromhex(
            "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
            "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
            "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
            "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
            "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
            "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
            "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
            "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
            "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
            "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
            "15728E5A8AACAA68FFFFFFFFFFFFFFFF"
        )

        self.b._calls_caps["conferenceVideo"] = True
        self.b.cfg.bridge.voip_video_codec = "jpeg"
        self.b.wx.call_media = lambda cid, clid, tok, timeout=10.0: asyncio.sleep(
            0,
            result=(
                self.media,
                {
                    "type": "media.ready",
                    "protocolVersion": 4,
                    "sendTracks": [
                        {
                            "media": "audio",
                            "id": 1,
                            "generation": 1,
                            "direction": "send",
                            "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                        },
                        {
                            "media": "video",
                            "id": 65537,
                            "generation": 1,
                            "direction": "send",
                            "active": True,
                            "format": {"codec": "jpeg", "maxWidth": 640, "maxHeight": 480, "maxFps": 15},
                        },
                    ],
                    "receiveTracks": [
                        {"media": "video", "id": 701, "direction": "receive", "participantId": "p1", "active": True, "format": {"codec": "jpeg"}},
                        {"media": "video", "id": 702, "direction": "receive", "participantId": "p2", "active": True, "format": {"codec": "jpeg"}},
                        {"media": "video", "id": 703, "direction": "receive", "participantId": "p3", "active": True, "format": {"codec": "jpeg"}},
                        {"media": "video", "id": 704, "direction": "receive", "participantId": "p4", "active": True, "format": {"codec": "jpeg"}},
                    ],
                },
            ),
        )

        loop = asyncio.get_running_loop()
        self.b._ntg_module_override = real_ntg
        self.b._ntg = None
        _, bridge_ntg = self.b._ensure_ntg()
        peer_ntg = real_ntg.NTgCalls()
        connected = asyncio.Event()
        conn_tags: set[str] = set()
        rx_cam_frames: list[tuple[bytes, int, int]] = []

        bridge_ntg.on_signaling_data(
            lambda uid, data, p=peer_ntg: loop.call_soon_threadsafe(p.send_signaling_data, 2, bytes(data))
        )
        peer_ntg.on_signaling_data(
            lambda uid, data, b_ntg=bridge_ntg: loop.call_soon_threadsafe(b_ntg.send_signaling_data, 999, bytes(data))
        )

        def _note_conn(tag: str, st: object) -> None:
            if "CONNECTED" in str(getattr(st, "state", st)).upper():
                conn_tags.add(tag)
                if len(conn_tags) >= 2:
                    loop.call_soon_threadsafe(connected.set)

        def _on_peer_frames(uid: int, mode: int, dev: int, frames: object) -> None:
            if int(dev) != int(real_ntg.StreamDevice.CAMERA):
                return
            for f in frames:  # type: ignore[attr-defined]
                fd = f.frame_data
                rx_cam_frames.append((bytes(f.data), int(fd.width), int(fd.height)))

        bridge_ntg.on_connection_change(lambda uid, st: _note_conn("bridge", st))
        peer_ntg.on_connection_change(lambda uid, st: _note_conn("peer", st))
        peer_ntg.on_frames(_on_peer_frames)

        entry_c = self.b._new_call_entry(
            "real-conf-grid-1",
            kind="conference",
            call_type="video",
            caller_id="wxid_alice",
            caller_name="Alice",
            thread_id="room1@chatroom",
            stage="connected",
            revision=1,
        )
        entry_c.update(
            claimed_by="voip",
            answered_by_tg=True,
            answered_by_voip=True,
            participants=[
                {"participantId": "p1", "contactId": "wxid_alice", "membership": "joined", "cameraEnabled": True},
                {"participantId": "p2", "contactId": "wxid_bob", "membership": "joined", "cameraEnabled": True},
                {"participantId": "p3", "contactId": "wxid_c", "membership": "joined", "cameraEnabled": True},
                {"participantId": "p4", "contactId": "wxid_d", "membership": "joined", "cameraEnabled": True},
            ],
        )
        ctx = {
            "mode": "incoming_invite",
            "user_id": 999,
            "wx_call_id": "real-conf-grid-1",
            "entry": entry_c,
            "video": True,
            "video_capable": True,
            "accepted": True,
            "tasks": set(),
        }
        self.b._active_voip_call = ctx

        jpg_p1 = _make_jpeg_bytes(160, 120, color=(235, 235, 235))
        jpg_p2 = _make_jpeg_bytes(160, 120, color=(45, 45, 45))
        jpg_p3 = _make_jpeg_bytes(160, 120, color=(115, 115, 115))
        jpg_p4 = _make_jpeg_bytes(160, 120, color=(175, 175, 175))

        try:
            await bridge_ntg.create_p2p_call(999)
            await self.b._configure_ntg_call_streams(real_ntg, bridge_ntg, 999, is_video=True)
            await peer_ntg.create_p2p_call(2)
            p_mic = real_ntg.AudioDescription(real_ntg.MediaSource.EXTERNAL, 48000, 1, "external", True)
            p_cam_play = real_ntg.VideoDescription(real_ntg.MediaSource.EXTERNAL, 0, 0, 0, "external", True)
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.CAPTURE, real_ntg.MediaDescription(p_mic, None, None, None)
            )
            await peer_ntg.set_stream_sources(
                2, real_ntg.StreamMode.PLAYBACK, real_ntg.MediaDescription(p_mic, None, p_cam_play, None)
            )

            ga_h = await bridge_ntg.init_exchange(999, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), None)
            gb = await peer_ntg.init_exchange(2, real_ntg.DhConfig(2, p_bytes, os.urandom(256)), ga_h)
            auth = await bridge_ntg.exchange_keys(999, gb, 0)
            await peer_ntg.exchange_keys(2, auth.g_a_or_b, auth.key_fingerprint)
            vers = bridge_ntg.get_protocol().library_versions
            await bridge_ntg.connect_p2p(999, [], vers, True, None)
            await peer_ntg.connect_p2p(2, [], vers, True, None)
            await asyncio.wait_for(connected.wait(), timeout=5.0)

            self.b._start_voip_media_session(ctx, entry_c, "ot-rcg", True)
            await self._wait_until(lambda: any(s.get("type") == "track.start" for s in self.media.sent))

            # Phase 1: 1-up native 160x120 over real WebRTC
            rx_cam_frames.clear()
            for _ in range(3):
                await self.media.queue.put({"type": "video.frame", "trackId": 701, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p1})
                await asyncio.sleep(0.05)
            await self._wait_until(lambda: any((w, h) == (160, 120) for _, w, h in rx_cam_frames), timeout=3.0)

            # Phase 2: 2-up vertical split (480x640 under jpeg dims) over real WebRTC
            rx_cam_frames.clear()
            for _ in range(3):
                await self.media.queue.put({"type": "video.frame", "trackId": 701, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p1})
                await self.media.queue.put({"type": "video.frame", "trackId": 702, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p2})
                await asyncio.sleep(0.07)
            await self._wait_until(lambda: any(h > w and w >= 400 for _, w, h in rx_cam_frames), timeout=3.0)
            raw2, rw2, rh2 = next((r, w, h) for r, w, h in reversed(rx_cam_frames) if h > w and w >= 400)
            self.assertGreater(raw2[(rh2 // 4) * rw2 + (rw2 // 2)], 175)
            self.assertLess(raw2[(rh2 * 3 // 4) * rw2 + (rw2 // 2)], 95)

            # Phase 3: 4-up 2x2 mosaic over real WebRTC
            rx_cam_frames.clear()
            for _ in range(3):
                await self.media.queue.put({"type": "video.frame", "trackId": 701, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p1})
                await self.media.queue.put({"type": "video.frame", "trackId": 702, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p2})
                await self.media.queue.put({"type": "video.frame", "trackId": 703, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p3})
                await self.media.queue.put({"type": "video.frame", "trackId": 704, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p4})
                await asyncio.sleep(0.08)
            await self._wait_until(lambda: len(rx_cam_frames) >= 2, timeout=3.0)
            raw4, rw4, rh4 = rx_cam_frames[-1]
            q_tl = raw4[(rh4 // 4) * rw4 + (rw4 // 4)]
            q_tr = raw4[(rh4 // 4) * rw4 + (rw4 * 3 // 4)]
            q_bl = raw4[(rh4 * 3 // 4) * rw4 + (rw4 // 4)]
            q_br = raw4[(rh4 * 3 // 4) * rw4 + (rw4 * 3 // 4)]
            self.assertGreater(q_tl, 175)
            self.assertLess(q_tr, 95)
            self.assertTrue(80 <= q_bl <= 150, f"unexpected q_bl={q_bl}")
            self.assertTrue(135 <= q_br <= 215, f"unexpected q_br={q_br}")

            # Phase 4: p2..p4 disable cameras -> snaps back to 160x120 1-up over real WebRTC!
            rx_cam_frames.clear()
            for pid in ("p2", "p3", "p4"):
                await self.b.handle_call_event(
                    {"type": "call.control", "callId": "real-conf-grid-1", "participantId": pid, "control": {"kind": "camera", "enabled": False}}
                )
            for _ in range(2):
                await self.media.queue.put({"type": "video.frame", "trackId": 701, "kind": WXCM_KIND_JPEG, "flags": 0, "payload": jpg_p1})
                await asyncio.sleep(0.05)
            await self._wait_until(lambda: any((w, h) == (160, 120) for _, w, h in rx_cam_frames), timeout=3.0)
        finally:
            entry_c["terminal"] = True
            await self.b._teardown_active_voip_call(discard_tg=False)
            try:
                await peer_ntg.stop(2)
            except Exception:
                pass
            peer_ref = [peer_ntg]
            peer_ntg = None
            await asyncio.to_thread(peer_ref.clear)
            if self.b._ntg is bridge_ntg:
                ntg_ref = [bridge_ntg]
                self.b._ntg = None
                bridge_ntg = None
                await asyncio.to_thread(ntg_ref.clear)

    async def test_voip_hevc_isolation_high_profile_psnr_and_hd_mosaic_resolution(self):
        """Native VoIP ignores CALL_HEVC_RECEIVE, encodes High-Profile Capped-CRF H.264 with higher PSNR & lower idle bitrate, and preserves HD mosaic resolution."""
        import math
        from PIL import Image, ImageDraw

        # 1) CALL_HEVC_RECEIVE=true (Mini App WebCodecs setting) must NOT inject "h265" into Native VoIP call.ready
        self.b.cfg.bridge.call_hevc_receive = True
        self.b.cfg.bridge.voip_video_codec = "h264"
        self.b.cfg.bridge.voip_video_quality = "720p"
        self.b._calls_caps["directVideo"] = True
        self.b._calls_video_caps = {"maxWidth": 1920, "maxHeight": 1080, "maxFps": 24}

        if ffmpeg_supports_libx264():
            ready_cmds: list[dict] = []

            async def on_cmd(cmd: dict):
                if cmd.get("type") == "call.ready" and cmd.get("ready") is True:
                    ready_cmds.append(cmd)
                if cmd.get("type") == "call.answer":
                    return {"type": "command.result", "status": "accepted", "ownerToken": "tok-hevc-iso"}
                return {"type": "command.result", "status": "accepted"}

            self.sock.on_command = on_cmd
            self.b.store.link("wxid_alice", -791, "Alice")
            await self.b.handle_call_event(
                {
                    "type": "call.offered",
                    "offer": {
                        "callId": "voip-hevc-iso-1",
                        "revision": 1,
                        "kind": "direct",
                        "callType": "video",
                        "callerId": "wxid_alice",
                    },
                }
            )
            await self._wait_until(lambda: (self.b._active_voip_call or {}).get("tg_call_id") is not None)
            req_call = [r for r in self.voip_client.requests if type(r).__name__ == "RequestCallRequest"][-1]
            await self.voip_client.fire_raw(
                types.UpdatePhoneCall(
                    phone_call=types.PhoneCallAccepted(
                        id=self.b._active_voip_call["tg_call_id"],
                        access_hash=888000999,
                        date=1700000000,
                        admin_id=777,
                        participant_id=999,
                        g_b=b"\xab" * 256,
                        protocol=req_call.protocol,
                    )
                )
            )
            await self.b._teardown_active_voip_call(discard_tg=False)
            self.assertGreaterEqual(len(ready_cmds), 1)
            self.assertEqual(ready_cmds[-1]["video"]["receiveCodecs"], ["h264", "jpeg"])

        # 2) HD conference 2x2 mosaic preserves 720p (720x808) and 1080p (960x1080) tile detail instead of clamping to 640x720
        tile_buf = (b"\xd0" * (480 * 640)) + (b"\x80" * (480 * 640 // 2))
        four_tiles = [(tile_buf, 480, 640, 0) for _ in range(4)]
        _, w720, h720, r720 = composite_i420_grid(four_tiles, max_width=720, max_height=1280)
        self.assertEqual((w720, h720, r720), (720, 808, 0))
        _, w1080, h1080, r1080 = composite_i420_grid(four_tiles, max_width=1080, max_height=1920)
        self.assertEqual((w1080, h1080, r1080), (960, 1080, 0))

        # 3) Real FFmpegVideoEncoder -> FFmpegVideoDecoder: High-Profile (profile_idc=100) H.264 achieves >= 35 dB PSNR
        # on high-motion 720p detail while keeping low-motion talking-head bitrate < 650 kbps
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not ffmpeg_supports_libx264(ffmpeg):
            return

        w, h, fps, n_frames = 720, 1280, 20, 18
        bg = Image.effect_mandelbrot((w, h), (-2.0, -1.5, 1.0, 1.5), 24)
        uv_planes = (b"\x7c" * (w * h // 4)) + (b"\x86" * (w * h // 4))

        def _build_frames(high_motion: bool) -> list[bytes]:
            seq: list[bytes] = []
            for idx in range(n_frames):
                im = bg.rotate(idx * 7) if high_motion else bg.copy()
                dr = ImageDraw.Draw(im)
                cx = (w // 4) + (idx * (24 if high_motion else 5)) % (w // 3)
                cy = (h // 4) + (idx * (18 if high_motion else 3)) % (h // 4)
                dr.rectangle([cx, cy, cx + w // 3, cy + h // 4], fill=215, outline=30, width=3)
                for k in range(0, h // 4, 10):
                    dr.line([cx + 8, cy + k, cx + w // 3 - 8, cy + k], fill=55, width=2)
                seq.append(im.tobytes() + uv_planes)
            return seq

        async def _run_encode_decode(src_seq: list[bytes]) -> tuple[list[bytes], list[bytes]]:
            aus: list[bytes] = []
            dec_out: list[bytes] = []
            enc = FFmpegVideoEncoder(
                codec="h264",
                max_width=h,
                max_height=w,
                max_fps=fps,
                on_packet=lambda _k, _fl, au: self._append_async(aus, au),
                ffmpeg_path=ffmpeg,
            )
            dec = FFmpegVideoDecoder(
                out_width=w,
                out_height=h,
                on_frame=lambda raw, _w, _h, _r: self._append_async(dec_out, raw),
                max_pending=32,
                ffmpeg_path=ffmpeg,
            )
            try:
                for raw in src_seq:
                    await enc.push_i420(raw, w, h, rotation_deg=0)
                    await asyncio.sleep(1.0 / fps + 0.004)
                await self._wait_until(lambda: len(aus) >= n_frames - 2, timeout=5.0)
            finally:
                await enc.close()
            try:
                for idx, au in enumerate(aus):
                    await dec.push_packet(WXCM_KIND_H264, 0x01 if idx == 0 else 0x00, au)
                await self._wait_until(lambda: len(dec_out) >= len(aus) - 1, timeout=5.0)
            finally:
                await dec.close()
            return aus, dec_out

        motion_src = _build_frames(high_motion=True)
        motion_aus, motion_dec = await _run_encode_decode(motion_src)
        # Inspect SPS NALU profile_idc in first IDR access unit -> High Profile (100 == 0x64)
        sps_idx = motion_aus[0].find(b"\x00\x00\x00\x01\x67")
        if sps_idx >= 0:
            profile_idc = motion_aus[0][sps_idx + 5]
        else:
            sps3 = motion_aus[0].find(b"\x00\x00\x01\x67")
            self.assertGreaterEqual(sps3, 0)
            profile_idc = motion_aus[0][sps3 + 4]
        self.assertEqual(profile_idc, 100)

        compared = min(len(motion_src), len(motion_dec))
        self.assertGreaterEqual(compared, 12)
        mse = sum(
            sum((a - b) ** 2 for a, b in zip(motion_src[i][: w * h : 16], motion_dec[i][: w * h : 16], strict=True))
            / (w * h // 16)
            for i in range(compared)
        ) / compared
        psnr_db = 10.0 * math.log10((255.0 * 255.0) / max(1e-9, mse))
        self.assertGreaterEqual(psnr_db, 35.0, f"High-motion 720p PSNR too blurry: {psnr_db:.2f} dB")

        talk_src = _build_frames(high_motion=False)
        talk_aus, _ = await _run_encode_decode(talk_src)
        talk_kbps = (sum(len(au) for au in talk_aus) * 8.0) / (len(talk_aus) / fps) / 1000.0
        self.assertLess(talk_kbps, 650.0, f"Low-motion talking-head stream wasted relay bandwidth: {talk_kbps:.1f} kbps")

        # 4) Planar I420 dynamic scaling preserves sharp diagonal/horizontal edges (>=17.6 dB vs 16.50 dB under BILINEAR)
        from bridge.voip_media import _scale_i420_planar

        edge_im = Image.new("L", (w, h), 40)
        edge_dr = ImageDraw.Draw(edge_im)
        for x in range(0, w, 16):
            edge_dr.line([x, 0, (x + 240) % w, h], fill=225, width=3)
        for y in range(0, h, 18):
            edge_dr.line([0, y, w, (y + 180) % h], fill=210, width=3)
        half_i420 = _scale_i420_planar(edge_im.tobytes() + uv_planes, w, h, w // 2, h // 2)
        up_y = Image.frombuffer("L", (w // 2, h // 2), half_i420[: (w // 2) * (h // 2)], "raw", "L", 0, 1).resize(
            (w, h), Image.Resampling.LANCZOS
        )
        scale_mse = sum((a - b) ** 2 for a, b in zip(edge_im.tobytes()[::4], up_y.tobytes()[::4], strict=True)) / (
            w * h // 4
        )
        scale_psnr = 10.0 * math.log10((255.0 * 255.0) / max(1e-9, scale_mse))
        self.assertGreaterEqual(scale_psnr, 17.6, f"I420 planar downscale too blurry: {scale_psnr:.2f} dB")


if __name__ == "__main__":
    unittest.main()
