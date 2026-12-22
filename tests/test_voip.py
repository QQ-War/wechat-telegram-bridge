"""Tests for Native Telegram P2P VoIP bridge: config, audio mixer, FFmpeg video pipes, /voip login, and P2P calls."""
from __future__ import annotations

import array
import asyncio
import tempfile
import unittest
from pathlib import Path

from bridge.config import BridgeConfig, load_config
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


if __name__ == "__main__":
    unittest.main()
