"""Real-time VoIP media primitives: 16 kHz PCM framing, conference audio mixer, ringback, and FFmpeg I420 video pipes."""
from __future__ import annotations

import array
import asyncio
from collections import deque
import contextlib
import io
import logging
import math
import re
import subprocess
import sys
import threading
import time
from typing import Any, Awaitable, Callable

from .stickers import find_ffmpeg
from .wechat import (
    WXCM_KIND_H264,
    WXCM_KIND_H265,
    WXCM_KIND_JPEG,
    WXCM_KIND_PCM_S16LE,
    WXCM_MAX_VIDEO_PAYLOAD,
    WeChatClient,
    WeChatError,
    encode_wxcm_frame,
)

log = logging.getLogger("bridge.voip")

# Uplink queue watermarks matching bridge/webapp/calls.py so agent-wechat's 8s uplink buffer never overflows.
TX_BACKLOG_SOFT_MS = 120.0
TX_BACKLOG_HARD_MS = 300.0
TX_QUIET_PEAK = 400
TX_JITTER_GRACE_MS = 160.0
VOIP_TX_SOFT_MS = 240.0
VOIP_TX_HARD_MS = 500.0
VOIP_TX_JITTER_GRACE_MS = 200.0
VOIP_RX_START_BUFFER_MS = 160.0
# Mean packetization lead of ntgcalls's 60ms Opus ptime relative to immediate WebRTC video RTP send.
VOIP_NTG_AUDIO_PIPELINE_LEAD_MS = 30.0
VOIP_MAX_AV_SYNC_DELAY_SECONDS = 0.220
# ntgcalls AudioSink::frame_time() is fixed at 10 ms (100 frames/s); AudioStreamer::send_data ignores data.size()
# and unconditionally reads (sample_rate * 2 // 100) * channel_count bytes per send_external_frame() call.
NTG_AUDIO_FRAME_MS = 10
VOIP_CONF_MAX_VIDEO_TILES = 4
_CONF_VIDEO_MAX_WIDTH = 640
_CONF_VIDEO_MAX_HEIGHT = 480
_CONF_VIDEO_MAX_FPS = 15
_GRID_BG_Y = 18
_GRID_BG_UV = 128

_LIBX264_CACHE: dict[str, bool] = {}
_START_CODE_RE = re.compile(rb"\x00\x00\x00\x01|(?<!\x00)\x00\x00\x01")
# Frame #0 primes 32 KiB (libavformat IO_BUFFER_SIZE) and frames #1..2 warm 4 KiB so avformat_find_stream_info +
# ffmpeg_sched exit startup probing even on 3-packet Linux pipe2 bursts; steady-state frames (#3+) align sub-1 KiB AUs
# to 1024B (libavformat RAW_PACKET_SIZE) while adding only 4 zero bytes to >=1 KiB video frames.
_RAW_READ_CHUNK_BYTES = 4096
_STEADY_READ_CHUNK_BYTES = 1024
_INITIAL_AVIO_PRIME_BYTES = 32768
_STARTUP_PRIME_FRAMES = 3
# Let spawned ffmpeg finish dynamic linking + avformat_find_stream_info on the 32 KiB AU #0 prime before AU #1 enters
# pipe:0, and separate sub-frame bursts by >=8 ms so each AU triggers its own input_thread read() wakeup (0 ms added to
# real-time 15-60 fps video streams).
_DECODER_STARTUP_SETTLE_SECONDS = 0.055
_DECODER_BURST_AU_GAP_SECONDS = 0.008


def ntg_audio_frame_samples(sample_rate: int) -> int:
    """Return the exact 10 ms mono PCM16 sample count required by `ntgcalls` `AudioSink::frame_size()`."""
    return max(1, (int(sample_rate) * 2 // 100) // 2)


def make_ntg_media_description(
    ntg_mod: Any,
    *,
    microphone: Any = None,
    speaker: Any = None,
    camera: Any = None,
    screen: Any = None,
) -> Any:
    """Build `ntgcalls.MediaDescription` with all 4 arguments required by pybind11 in `ntgcalls` v3."""
    return ntg_mod.MediaDescription(
        microphone=microphone,
        speaker=speaker,
        camera=camera,
        screen=screen,
    )


def make_ntg_frame_data(
    ntg_mod: Any,
    timestamp_ms: int,
    rotation_deg: int = 0,
    width: int = 0,
    height: int = 0,
) -> Any:
    """Build `ntgcalls.FrameData` using `ntgcalls.VideoRotation` as required by pybind11 in `ntgcalls` v3."""
    norm_deg = (round(int(rotation_deg) / 90) % 4) * 90
    rot_enum = getattr(ntg_mod, "VideoRotation", None)
    rot_val: Any = rot_enum(norm_deg) if rot_enum is not None else norm_deg
    return ntg_mod.FrameData(int(timestamp_ms), rot_val, int(width), int(height))


def _decode_jpeg_to_i420(payload: bytes, max_w: int, max_h: int) -> tuple[bytes, int, int] | None:
    """Decode a single JPEG frame into an unpadded proportional planar I420 buffer within (max_w, max_h)."""
    from PIL import Image

    with Image.open(io.BytesIO(payload)) as im:
        src_w, src_h = im.size
        if src_w <= 0 or src_h <= 0:
            return None
        ycbcr = im.convert("YCbCr")
        lim_long = max(2, max(int(max_w), int(max_h)))
        lim_short = max(2, min(int(max_w), int(max_h)))
        box_w, box_h = (lim_long, lim_short) if src_w >= src_h else (lim_short, lim_long)
        scale = min(1.0, box_w / src_w, box_h / src_h)
        scaled_w = max(2, min(box_w, int(round(src_w * scale / 2.0)) * 2))
        scaled_h = max(2, min(box_h, int(round(src_h * scale / 2.0)) * 2))
        if (scaled_w, scaled_h) != (src_w, src_h):
            ycbcr = ycbcr.resize((scaled_w, scaled_h), Image.Resampling.LANCZOS)
        y_ch, cb_ch, cr_ch = ycbcr.split()
        half = (scaled_w // 2, scaled_h // 2)
        u_plane = cb_ch.resize(half, Image.Resampling.LANCZOS).tobytes()
        v_plane = cr_ch.resize(half, Image.Resampling.LANCZOS).tobytes()
        return y_ch.tobytes() + u_plane + v_plane, scaled_w, scaled_h


def _scale_i420_planar(raw: bytes, src_w: int, src_h: int, dst_w: int, dst_h: int) -> bytes:
    """Scale planar I420 (YUV420p) buffer from `(src_w, src_h)` to even `(dst_w, dst_h)` using Pillow C SIMD."""
    if (src_w, src_h) == (dst_w, dst_h):
        return raw
    from PIL import Image

    y_sz = src_w * src_h
    c_sw, c_sh = src_w // 2, src_h // 2
    uv_sz = c_sw * c_sh
    c_dw, c_dh = dst_w // 2, dst_h // 2
    mv = memoryview(raw)
    filt = Image.Resampling.LANCZOS
    y_out = Image.frombuffer("L", (src_w, src_h), mv[:y_sz], "raw", "L", 0, 1).resize((dst_w, dst_h), filt).tobytes()
    u_out = (
        Image.frombuffer("L", (c_sw, c_sh), mv[y_sz : y_sz + uv_sz], "raw", "L", 0, 1)
        .resize((c_dw, c_dh), filt)
        .tobytes()
    )
    v_out = (
        Image.frombuffer("L", (c_sw, c_sh), mv[y_sz + uv_sz : y_sz + 2 * uv_sz], "raw", "L", 0, 1)
        .resize((c_dw, c_dh), filt)
        .tobytes()
    )
    return y_out + u_out + v_out


def _prepare_i420_tile_planes(
    raw: bytes,
    src_w: int,
    src_h: int,
    rotation_deg: int,
    cell_w: int,
    cell_h: int,
    cache: dict[str, Any] | None = None,
) -> tuple[Any, Any, Any, int, int]:
    """Rotate a planar I420 frame upright and proportionally fit it inside `(cell_w, cell_h)` with optional caching."""
    from PIL import Image

    rot = (round(int(rotation_deg) / 90) % 4) * 90
    cache_key = (id(raw), len(raw), src_w, src_h, rot, cell_w, cell_h)
    if cache is not None and cache.get("key") == cache_key:
        return cache["planes"]

    y_sz = src_w * src_h
    c_sw, c_sh = src_w // 2, src_h // 2
    uv_sz = c_sw * c_sh
    mv = memoryview(raw)
    y_im = Image.frombuffer("L", (src_w, src_h), mv[:y_sz], "raw", "L", 0, 1)
    u_im = Image.frombuffer("L", (c_sw, c_sh), mv[y_sz : y_sz + uv_sz], "raw", "L", 0, 1)
    v_im = Image.frombuffer("L", (c_sw, c_sh), mv[y_sz + uv_sz : y_sz + 2 * uv_sz], "raw", "L", 0, 1)

    if rot == 90:
        y_im = y_im.transpose(Image.Transpose.ROTATE_270)
        u_im = u_im.transpose(Image.Transpose.ROTATE_270)
        v_im = v_im.transpose(Image.Transpose.ROTATE_270)
        up_w, up_h = src_h, src_w
    elif rot == 180:
        y_im = y_im.transpose(Image.Transpose.ROTATE_180)
        u_im = u_im.transpose(Image.Transpose.ROTATE_180)
        v_im = v_im.transpose(Image.Transpose.ROTATE_180)
        up_w, up_h = src_w, src_h
    elif rot == 270:
        y_im = y_im.transpose(Image.Transpose.ROTATE_90)
        u_im = u_im.transpose(Image.Transpose.ROTATE_90)
        v_im = v_im.transpose(Image.Transpose.ROTATE_90)
        up_w, up_h = src_h, src_w
    else:
        up_w, up_h = src_w, src_h

    avail_w = max(2, (int(cell_w) - 2) & ~1)
    avail_h = max(2, (int(cell_h) - 2) & ~1)
    scale = min(avail_w / max(1, up_w), avail_h / max(1, up_h))
    fit_w = max(2, min(avail_w, int(round(up_w * scale / 2.0)) * 2))
    fit_h = max(2, min(avail_h, int(round(up_h * scale / 2.0)) * 2))
    if (fit_w, fit_h) != (up_w, up_h):
        filt = Image.Resampling.LANCZOS
        half_fit = (fit_w // 2, fit_h // 2)
        y_im = y_im.resize((fit_w, fit_h), filt)
        u_im = u_im.resize(half_fit, filt)
        v_im = v_im.resize(half_fit, filt)

    res = (y_im, u_im, v_im, fit_w, fit_h)
    if cache is not None:
        cache["key"] = cache_key
        cache["planes"] = res
    return res


def composite_i420_grid(
    tiles: list[tuple[bytes, int, int, int]],
    *,
    max_width: int = 640,
    max_height: int = 960,
    caches: list[dict[str, Any] | None] | None = None,
) -> tuple[bytes, int, int, int]:
    """Composite 1..4 planar I420 video tiles into a single frame:
    - 1 tile: zero-copy native aspect-ratio passthrough (preserves rotation flag)
    - 2 tiles: 1x2 vertical split on upright portrait canvas
    - 3..4 tiles: 2x2 mosaic (3rd tile centered horizontally on bottom row when n == 3)
    """
    if not tiles:
        raise ValueError("composite_i420_grid requires at least one tile")
    if len(tiles) == 1:
        raw, w, h, rot = tiles[0]
        return raw, int(w), int(h), (round(int(rot) / 90) % 4) * 90

    from PIL import Image

    selected = tiles[:VOIP_CONF_MAX_VIDEO_TILES]
    n = len(selected)
    short_lim = min(960, max(128, min(int(max_width), int(max_height))))
    long_lim = min(1440, max(128, max(int(max_width), int(max_height))))
    canvas_w = max(64, short_lim & ~3)

    if n == 2:
        canvas_h = max(64, min(long_lim, round(canvas_w * 3 / 2)) & ~3)
        cell_w, cell_h = canvas_w, canvas_h // 2
        slots = [(0, 0), (0, cell_h)]
    else:
        canvas_h = max(64, min(long_lim, round(canvas_w * 9 / 8)) & ~3)
        cell_w, cell_h = canvas_w // 2, canvas_h // 2
        if n == 3:
            slots = [(0, 0), (cell_w, 0), ((canvas_w - cell_w) // 2 & ~1, cell_h)]
        else:
            slots = [(0, 0), (cell_w, 0), (0, cell_h), (cell_w, cell_h)]

    y_canvas = Image.new("L", (canvas_w, canvas_h), _GRID_BG_Y)
    u_canvas = Image.new("L", (canvas_w // 2, canvas_h // 2), _GRID_BG_UV)
    v_canvas = Image.new("L", (canvas_w // 2, canvas_h // 2), _GRID_BG_UV)

    for idx, (raw, tw, th, trot) in enumerate(selected):
        tile_cache = caches[idx] if (caches is not None and idx < len(caches)) else None
        y_im, u_im, v_im, fit_w, fit_h = _prepare_i420_tile_planes(
            raw, int(tw), int(th), int(trot), cell_w, cell_h, tile_cache
        )
        sx, sy = slots[idx]
        ox = (sx + (cell_w - fit_w) // 2) & ~1
        oy = (sy + (cell_h - fit_h) // 2) & ~1
        y_canvas.paste(y_im, (ox, oy))
        u_canvas.paste(u_im, (ox // 2, oy // 2))
        v_canvas.paste(v_im, (ox // 2, oy // 2))

    return y_canvas.tobytes() + u_canvas.tobytes() + v_canvas.tobytes(), canvas_w, canvas_h, 0


def pcm_peak(data: bytes) -> int:
    """Return peak absolute amplitude (0..32768) of a 16-bit signed little-endian PCM buffer."""
    usable = len(data) & ~1
    if usable <= 0 or not any(data[:usable]):
        return 0
    samples = array.array("h")
    samples.frombytes(data[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    lo, hi = min(samples), max(samples)
    return -lo if -lo > hi else hi


def soft_clip_s16(val: float) -> int:
    """Smoothly compress summed PCM16 samples above 50% full scale (matches bridge/web/worklet.js softClip)."""
    norm = val / 32768.0
    mag = -norm if norm < 0.0 else norm
    if mag > 0.5:
        bent = 0.5 + 0.5 * math.tanh((mag - 0.5) / 0.5)
        norm = -bent if norm < 0.0 else bent
    if norm <= -1.0:
        return -32768
    if norm >= 1.0:
        return 32767
    return round(norm * 32768.0) if norm < 0.0 else round(norm * 32767.0)


class PcmFrameSlicer:
    """Slice arbitrary incoming PCM_S16LE byte chunks into exact fixed-duration frames (e.g. 320 B = 10 ms @ 16 kHz)."""

    def __init__(self, frame_bytes: int = 320) -> None:
        if frame_bytes <= 0 or (frame_bytes & 1):
            raise ValueError(f"frame_bytes must be a positive even integer, not {frame_bytes!r}")
        self.frame_bytes = frame_bytes
        self._buf = bytearray()

    def push(self, data: bytes | bytearray | memoryview) -> list[bytes]:
        if not data:
            return []
        self._buf.extend(data)
        out: list[bytes] = []
        fb = self.frame_bytes
        idx = 0
        total = len(self._buf)
        while total - idx >= fb:
            out.append(bytes(self._buf[idx:idx + fb]))
            idx += fb
        if idx:
            del self._buf[:idx]
        return out

    def clear(self) -> None:
        self._buf.clear()


def _last_pcm16_sample(chunk: bytes, default: int = 0) -> int:
    usable = len(chunk) & ~1
    if usable < 2:
        return default
    return int.from_bytes(chunk[usable - 2 : usable], "little", signed=True)


def _crossfade_pcm16_head(chunk: bytes, prev_sample: int, fade_samples: int = 8) -> bytes:
    usable = len(chunk) & ~1
    if usable <= 0:
        return chunk
    arr = array.array("h")
    arr.frombytes(chunk[:usable])
    if sys.byteorder != "little":
        arr.byteswap()
    fade_n = min(fade_samples, len(arr))
    for i in range(fade_n):
        alpha = (i + 1) / (fade_n + 1)
        arr[i] = max(-32768, min(32767, round(prev_sample * (1.0 - alpha) + arr[i] * alpha)))
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


class UplinkBacklogTrimmer:
    """Estimate queued samples in agent-wechat's wall-clock uplink and shed surplus chunks."""

    def __init__(
        self,
        sample_rate: int = 16000,
        *,
        soft_ms: float = TX_BACKLOG_SOFT_MS,
        hard_ms: float = TX_BACKLOG_HARD_MS,
        quiet_peak: int = TX_QUIET_PEAK,
        jitter_grace_ms: float = TX_JITTER_GRACE_MS,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.soft_ms = float(soft_ms)
        self.hard_ms = float(hard_ms)
        self.quiet_peak = int(quiet_peak)
        self.jitter_grace_ms = max(0.0, float(jitter_grace_ms))
        self.trimmed_samples = 0
        self._backlog = 0.0
        self._last_at = 0.0

    def reset(self) -> None:
        self._backlog = 0.0
        self._last_at = 0.0

    def should_drop(self, num_samples: int, peak: int, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        rate = self.sample_rate
        if self._last_at > 0.0 and ts > self._last_at:
            # Allow bounded starvation credit (-jitter_grace_ms) so a 1.0x real-time stream catching up after
            # a jitter or event-loop stall never ratchets _backlog upward into false consonant drops.
            min_backlog = -(rate * self.jitter_grace_ms / 1000.0)
            self._backlog = max(min_backlog, self._backlog - (ts - self._last_at) * rate)
        self._last_at = ts
        after_ms = (self._backlog + num_samples) * 1000.0 / rate
        if after_ms > self.hard_ms or (after_ms > self.soft_ms and peak < self.quiet_peak):
            self.trimmed_samples += num_samples
            return True
        self._backlog += num_samples
        return False


class _MixerTrack:
    __slots__ = (
        "samples",
        "read_pos",
        "active",
        "catching_up",
        "last_sample",
        "last_active_peak",
        "fade_from",
        "last_seq",
        "target_samples",
        "underrun_at",
        "mid_speech_underrun",
        "updated_at",
    )

    def __init__(self, now: float, target_samples: int) -> None:
        self.samples: array.array = array.array("h")
        self.read_pos: float = 0.0
        self.active: bool = False
        self.catching_up: bool = False
        self.last_sample: int = 0
        self.last_active_peak: int = 0
        self.fade_from: int | None = None
        self.last_seq: int | None = None
        self.target_samples: int = target_samples
        self.underrun_at: float = -1e9
        self.mid_speech_underrun: bool = False
        self.updated_at: float = now


class ConferenceAudioMixer:
    """Thread-safe adaptive elastic jitter buffer & multi-party PCM16 mixer for 1v1 and conference VoIP calls."""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_samples: int = 160,
        *,
        start_buffer_ms: float = 80.0,
        max_backlog_ms: float = 400.0,
        idle_timeout_s: float = 30.0,
        fast_resume_ms: float = 40.0,
        tail_flush_s: float = 0.18,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.frame_samples = max(1, int(frame_samples))
        self.start_samples = max(self.frame_samples, round(self.sample_rate * start_buffer_ms / 1000.0))
        self.max_samples = max(
            self.start_samples + self.frame_samples * 2,
            round(self.sample_rate * max_backlog_ms / 1000.0),
        )
        self.fast_resume_samples = max(
            self.frame_samples,
            min(self.start_samples, round(self.sample_rate * fast_resume_ms / 1000.0)),
        )
        self.max_target_samples = min(
            max(self.start_samples, round(self.sample_rate * 260.0 / 1000.0)),
            self.max_samples - self.frame_samples,
        )
        self.elastic_high_extra = max(self.frame_samples * 3, round(self.sample_rate * 0.100))
        self.elastic_low_extra = max(self.frame_samples, round(self.sample_rate * 0.040))
        self.idle_timeout_s = float(idle_timeout_s)
        self.tail_flush_s = max(0.04, float(tail_flush_s))
        self._lock = threading.Lock()
        self._tracks: dict[int, _MixerTrack] = {}
        self._silence = b"\x00" * (self.frame_samples * 2)

    @property
    def track_count(self) -> int:
        with self._lock:
            return len(self._tracks)

    def max_buffered_ms(self) -> float:
        """Return the highest currently buffered audio duration (ms) across active tracks."""
        with self._lock:
            if not self._tracks:
                return 0.0
            best = 0.0
            for tr in self._tracks.values():
                avail = len(tr.samples) - tr.read_pos
                if avail > best:
                    best = avail
            return best * 1000.0 / self.sample_rate

    def remove_track(self, track_id: int) -> None:
        with self._lock:
            self._tracks.pop(int(track_id), None)

    def clear(self) -> None:
        with self._lock:
            self._tracks.clear()

    def push_track(
        self,
        track_id: int,
        pcm: bytes,
        *,
        now: float | None = None,
        sequence: int | None = None,
    ) -> None:
        usable = len(pcm) & ~1
        if usable <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        arr = array.array("h")
        arr.frombytes(pcm[:usable])
        if sys.byteorder != "little":
            arr.byteswap()

        tid = int(track_id)
        with self._lock:
            tr = self._tracks.get(tid)
            if tr is None:
                tr = _MixerTrack(ts, self.start_samples)
                self._tracks[tid] = tr
            else:
                tr.updated_at = ts

            if sequence is not None:
                seq_i = int(sequence)
                if tr.last_seq is not None and seq_i > tr.last_seq + 1 and len(arr) > 0:
                    cur_i = int(tr.read_pos)
                    prev_s = tr.samples[-1] if len(tr.samples) > cur_i else tr.last_sample
                    fade_n = min(8, len(arr))
                    for i in range(fade_n):
                        alpha = (i + 1) / (fade_n + 1)
                        arr[i] = max(-32768, min(32767, round(prev_s * (1.0 - alpha) + arr[i] * alpha)))
                tr.last_seq = seq_i

            tr.samples.extend(arr)
            avail = len(tr.samples) - tr.read_pos
            if avail > self.max_samples:
                keep = max(tr.target_samples, self.start_samples)
                new_start = max(0, len(tr.samples) - keep)
                prev_s = tr.samples[new_start - 1] if new_start > 0 else tr.last_sample
                del tr.samples[:new_start]
                tr.read_pos = 0.0
                fade_n = min(8, len(tr.samples))
                for i in range(fade_n):
                    alpha = (i + 1) / (fade_n + 1)
                    tr.samples[i] = max(
                        -32768, min(32767, round(prev_s * (1.0 - alpha) + tr.samples[i] * alpha))
                    )

    def mix_frame(self, *, now: float | None = None) -> bytes:
        ts = time.monotonic() if now is None else float(now)
        n = self.frame_samples
        with self._lock:
            if not self._tracks:
                return self._silence
            acc: list[int] | None = None
            contributing = 0

            for tid, tr in list(self._tracks.items()):
                avail = len(tr.samples) - tr.read_pos
                if avail <= 0.5 and (ts - tr.updated_at) > self.idle_timeout_s:
                    self._tracks.pop(tid, None)
                    continue
                if not tr.active:
                    if avail <= 0.5 and (ts - tr.updated_at) > 1.5:
                        tr.target_samples = self.start_samples
                    is_fast_resume = tr.mid_speech_underrun and (ts - tr.underrun_at) <= 0.22
                    if is_fast_resume:
                        need = self.fast_resume_samples
                    elif avail >= n and (ts - tr.updated_at) >= self.tail_flush_s:
                        need = n
                    else:
                        need = tr.target_samples

                    if avail < need:
                        if tr.last_sample != 0:
                            if acc is None:
                                acc = [0] * n
                            cur = float(tr.last_sample)
                            for i in range(n):
                                cur *= 0.85
                                if abs(cur) < 1.0:
                                    cur = 0.0
                                    break
                                acc[i] += round(cur)
                            tr.last_sample = round(cur)
                        continue

                    if is_fast_resume:
                        tr.target_samples = min(
                            self.max_target_samples,
                            tr.target_samples + max(self.frame_samples, round(self.sample_rate * 0.025)),
                        )
                    tr.active = True
                    tr.catching_up = False
                    tr.mid_speech_underrun = False
                    tr.fade_from = tr.last_sample

                contributing += 1
                if acc is None:
                    acc = [0] * n

                if tr.catching_up:
                    if avail <= tr.target_samples + self.elastic_low_extra or avail < n * 2:
                        tr.catching_up = False
                        tr.read_pos = float(min(len(tr.samples), round(tr.read_pos)))
                elif avail > tr.target_samples + self.elastic_high_extra and avail >= n * 2:
                    tr.catching_up = True

                step = 1.015 if tr.catching_up else 1.0

                buf = tr.samples
                buf_len = len(buf)
                track_vals = [0] * n
                take = 0
                frame_peak = 0
                if step == 1.0 and tr.read_pos == int(tr.read_pos):
                    start_i = int(tr.read_pos)
                    rem = buf_len - start_i
                    take = n if rem >= n else rem
                    for i in range(take):
                        v = buf[start_i + i]
                        track_vals[i] = v
                        av = -v if v < 0 else v
                        if av > frame_peak:
                            frame_peak = av
                    tr.read_pos = float(start_i + take)
                else:
                    pos = tr.read_pos
                    for i in range(n):
                        idx = int(pos)
                        if idx >= buf_len:
                            break
                        frac = pos - idx
                        if frac <= 1e-6 or idx + 1 >= buf_len:
                            v = buf[idx]
                        else:
                            s0 = buf[idx]
                            v = round(s0 + (buf[idx + 1] - s0) * frac)
                        track_vals[i] = v
                        av = -v if v < 0 else v
                        if av > frame_peak:
                            frame_peak = av
                        pos += step
                        take = i + 1
                    tr.read_pos = pos

                if tr.fade_from is not None and take > 0:
                    prev_s = tr.fade_from
                    tr.fade_from = None
                    if prev_s != track_vals[0]:
                        fade_n = min(8, take)
                        for i in range(fade_n):
                            alpha = (i + 1) / (fade_n + 1)
                            track_vals[i] = round(prev_s * (1.0 - alpha) + track_vals[i] * alpha)

                last = track_vals[take - 1] if take > 0 else tr.last_sample
                if take > 0:
                    tr.last_active_peak = frame_peak
                for i in range(take):
                    acc[i] += track_vals[i]

                if take < n or int(tr.read_pos) >= buf_len:
                    if take < n:
                        tr.active = False
                        tr.mid_speech_underrun = (
                            frame_peak > 400 or tr.last_active_peak > 400 or abs(last) > 400
                        )
                        tr.last_active_peak = 0
                        if tr.mid_speech_underrun:
                            tr.underrun_at = ts
                        del tr.samples[:]
                        tr.read_pos = 0.0
                        cur = float(last)
                        for i in range(take, n):
                            cur *= 0.85
                            if abs(cur) < 1.0:
                                cur = 0.0
                                break
                            acc[i] += round(cur)
                        last = round(cur)
                    elif int(tr.read_pos) >= buf_len:
                        del tr.samples[:]
                        tr.read_pos = 0.0
                elif int(tr.read_pos) >= 2048:
                    drop_n = int(tr.read_pos)
                    del tr.samples[:drop_n]
                    tr.read_pos -= drop_n

                tr.last_sample = last

            if acc is None:
                return self._silence

            if contributing <= 1:
                out = array.array(
                    "h",
                    (-32768 if s < -32768 else (32767 if s > 32767 else s) for s in acc),
                )
            else:
                out = array.array(
                    "h",
                    (s if -16384 <= s <= 16384 else soft_clip_s16(float(s)) for s in acc),
                )
            if sys.byteorder != "little":
                out.byteswap()
            return out.tobytes()


class RingbackToneGenerator:
    """Dual-sine (440 Hz + 480 Hz) North American / ITU soft ringback generator with click-free linear ramps."""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_samples: int = 160,
        *,
        freq1: float = 440.0,
        freq2: float = 480.0,
        on_seconds: float = 1.0,
        off_seconds: float = 3.0,
        peak: int = 4100,
        ramp_ms: float = 15.0,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.frame_samples = max(1, int(frame_samples))
        self.freq1 = float(freq1)
        self.freq2 = float(freq2)
        self.on_samples = max(1, round(self.sample_rate * max(0.05, on_seconds)))
        self.off_samples = max(0, round(self.sample_rate * max(0.0, off_seconds)))
        self.cycle_samples = self.on_samples + self.off_samples
        self.peak = max(100, min(20000, int(peak)))
        self.ramp_samples = max(1, min(self.on_samples // 2, round(self.sample_rate * ramp_ms / 1000.0)))
        self._pos = 0
        self._silence = b"\x00" * (self.frame_samples * 2)

    def next_frame(self) -> bytes:
        n = self.frame_samples
        pos = self._pos
        cycle = self.cycle_samples
        on_n = self.on_samples
        c_start = pos % cycle
        if c_start >= on_n and c_start + n <= cycle:
            self._pos = pos + n
            return self._silence

        sr = self.sample_rate
        w1 = 2.0 * math.pi * self.freq1 / sr
        w2 = 2.0 * math.pi * self.freq2 / sr
        amp = self.peak * 0.5
        ramp = self.ramp_samples
        out = array.array("h", [0] * n)
        for i in range(n):
            idx = pos + i
            in_cycle = idx % cycle
            if in_cycle >= on_n:
                continue
            env = 1.0
            if in_cycle < ramp:
                env = in_cycle / ramp
            elif on_n - 1 - in_cycle < ramp:
                env = (on_n - 1 - in_cycle) / ramp
            val = amp * env * (math.sin(w1 * idx) + math.sin(w2 * idx))
            out[i] = max(-32768, min(32767, round(val)))
        self._pos = pos + n
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


# ---------------------------------------------------------------------------
# 1v1 Video: capability check, rotation mapping, bitstream splitters & FFmpeg
# ---------------------------------------------------------------------------


def ffmpeg_supports_libx264(ffmpeg_path: str | None = None) -> bool:
    exe = ffmpeg_path or find_ffmpeg()
    if not exe:
        return False
    cached = _LIBX264_CACHE.get(exe)
    if cached is not None:
        return cached
    try:
        res = subprocess.run(
            [exe, "-hide_banner", "-encoders"],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        supported = b"libx264" in res.stdout
    except Exception:
        supported = False
    _LIBX264_CACHE[exe] = supported
    return supported


def rotation_to_wxcm_flag(rotation_deg: int) -> int:
    """Map clockwise WebRTC rotation degrees (0/90/180/270) to WXCM rotation flag bits (0/0x04/0x08/0x0c)."""
    rot = int(rotation_deg) % 360
    if rot == 90:
        return 0x04
    if rot == 180:
        return 0x08
    if rot == 270:
        return 0x0C
    return 0x00


def wxcm_flag_to_rotation(flags: int) -> int:
    """Extract clockwise rotation degrees (0/90/180/270) from WXCM video frame flags."""
    bits = int(flags) & 0x0C
    if bits == 0x04:
        return 90
    if bits == 0x08:
        return 180
    if bits == 0x0C:
        return 270
    return 0


def fit_even_dims(src_w: int, src_h: int, max_w: int, max_h: int) -> tuple[int, int]:
    """Scale (src_w, src_h) down proportionally to fit orientation-independently inside (max_w, max_h) with even sides."""
    sw = max(16, int(src_w))
    sh = max(16, int(src_h))
    lim_long = max(64, max(int(max_w), int(max_h)))
    lim_short = max(64, min(int(max_w), int(max_h)))
    box_w, box_h = (lim_long, lim_short) if sw >= sh else (lim_short, lim_long)
    scale = min(1.0, box_w / sw, box_h / sh)
    out_w = max(16, int(round(sw * scale / 2.0)) * 2)
    out_h = max(16, int(round(sh * scale / 2.0)) * 2)
    return out_w, out_h


def _nal_info(nal_with_sc: bytes | bytearray) -> tuple[int, bool]:
    """Return (nal_unit_type, first_mb_is_zero) for an H.264 Annex-B NAL unit starting with 00 00 01 or 00 00 00 01."""
    sc_len = 4 if nal_with_sc[:4] == b"\x00\x00\x00\x01" else 3
    if len(nal_with_sc) <= sc_len:
        return 0, False
    nal_type = nal_with_sc[sc_len] & 0x1F
    # In Exp-Golomb UE(v), code_num == 0 is encoded as a single '1' bit at the MSB of the slice header.
    first_mb_zero = bool(len(nal_with_sc) > sc_len + 1 and (nal_with_sc[sc_len + 1] & 0x80))
    return nal_type, first_mb_zero


class AnnexBSplitter:
    """Split a continuous H.264 Annex-B byte stream into (access_unit_bytes, is_keyframe) tuples."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._cur_au = bytearray()
        self._has_vcl = False
        self._is_idr = False

    def _consume_nal(self, nal: bytes, emitted: list[tuple[bytes, bool]]) -> None:
        nal_type, first_mb_zero = _nal_info(nal)
        starts_new_au = self._has_vcl and (
            nal_type in (6, 7, 8, 9)
            or (nal_type in (1, 5) and first_mb_zero)
        )
        if starts_new_au and self._cur_au:
            emitted.append((bytes(self._cur_au), self._is_idr))
            self._cur_au.clear()
            self._has_vcl = False
            self._is_idr = False
        self._cur_au.extend(nal)
        if nal_type in (1, 5):
            self._has_vcl = True
            if nal_type == 5:
                self._is_idr = True

    def feed(self, data: bytes | bytearray | memoryview) -> list[tuple[bytes, bool]]:
        if data:
            self._buf.extend(data)
        matches = list(_START_CODE_RE.finditer(self._buf))
        if len(matches) < 2:
            return []
        emitted: list[tuple[bytes, bool]] = []
        for idx in range(len(matches) - 1):
            start = matches[idx].start()
            end = matches[idx + 1].start()
            self._consume_nal(bytes(self._buf[start:end]), emitted)
        keep_from = matches[-1].start()
        if keep_from > 0:
            del self._buf[:keep_from]
        return emitted

    def pending_is_idr(self) -> bool:
        """True when buffered NAL units belong to an IDR keyframe AU."""
        if self._is_idr:
            return True
        for m in _START_CODE_RE.finditer(self._buf):
            pos = m.end()
            if pos < len(self._buf) and (self._buf[pos] & 0x1F) == 5:
                return True
        return False

    def flush_if_vcl(self) -> list[tuple[bytes, bool]]:
        """Emit the buffered trailing NAL immediately when it already completes a single-slice VCL frame."""
        if not self._buf:
            if self._has_vcl and self._cur_au:
                au = (bytes(self._cur_au), self._is_idr)
                self._cur_au.clear()
                self._has_vcl = False
                self._is_idr = False
                return [au]
            return []
        m = _START_CODE_RE.search(self._buf)
        if m is None:
            return []
        tail_nal = bytes(self._buf[m.start():])
        nal_type, _ = _nal_info(tail_nal)
        if nal_type not in (1, 5) and not self._has_vcl:
            return []
        return self.flush()

    def flush(self) -> list[tuple[bytes, bool]]:
        emitted: list[tuple[bytes, bool]] = []
        if self._buf:
            m = _START_CODE_RE.search(self._buf)
            if m is not None:
                self._consume_nal(bytes(self._buf[m.start():]), emitted)
            self._buf.clear()
        if self._has_vcl and self._cur_au:
            emitted.append((bytes(self._cur_au), self._is_idr))
        self._cur_au.clear()
        self._has_vcl = False
        self._is_idr = False
        return emitted


class MjpegSplitter:
    """Split an image2pipe MJPEG byte stream on SOI (FFD8) .. EOI (FFD9) markers."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes | bytearray | memoryview) -> list[bytes]:
        if data:
            self._buf.extend(data)
        out: list[bytes] = []
        while True:
            soi = self._buf.find(b"\xff\xd8")
            if soi < 0:
                self._buf.clear()
                break
            if soi > 0:
                del self._buf[:soi]
            eoi = self._buf.find(b"\xff\xd9", 2)
            if eoi < 0:
                break
            end = eoi + 2
            out.append(bytes(self._buf[:end]))
            del self._buf[:end]
        return out


async def _terminate_proc(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    if proc.stdin is not None:
        with contextlib.suppress(Exception):
            proc.stdin.close()
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    try:
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
    finally:
        for stream in (proc.stdout, proc.stderr):
            tr = getattr(stream, "_transport", None)
            if tr is not None:
                with contextlib.suppress(Exception):
                    tr.close()


async def _drain_ffmpeg_stderr(proc: asyncio.subprocess.Process, label: str) -> None:
    if proc.stderr is None:
        return
    last_logged = -1e9
    try:
        while True:
            raw = await proc.stderr.read(8192)
            if not raw:
                break
            now = time.monotonic()
            if now - last_logged >= 10.0:
                msg = raw.decode("utf-8", errors="replace").strip()
                if msg:
                    last_logged = now
                    log.warning("FFmpeg %s stderr: %s", label, msg[:400])
    except (ConnectionError, OSError):
        pass
    except asyncio.CancelledError:
        raise


_MAX_SPS_CROP_PIXELS = 127
_H264_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})


class _RbspBitReader:
    """Bit-level ITU-T H.264/H.265 RBSP reader stripping `00 00 03` emulation-prevention bytes."""

    __slots__ = ("_buf", "_pos", "_nbits")

    def __init__(self, nalu: bytes | memoryview) -> None:
        raw = bytearray()
        zeros = 0
        for b in nalu:
            if zeros >= 2 and b == 3:
                zeros = 0
                continue
            raw.append(b)
            zeros = zeros + 1 if b == 0 else 0
        self._buf = bytes(raw)
        self._pos = 0
        self._nbits = len(self._buf) * 8

    def skip(self, count: int) -> bool:
        if count < 0 or self._pos + count > self._nbits:
            return False
        self._pos += count
        return True

    def read(self, count: int) -> int | None:
        if count < 0 or self._pos + count > self._nbits:
            return None
        val = 0
        buf = self._buf
        pos = self._pos
        for _ in range(count):
            val = (val << 1) | ((buf[pos >> 3] >> (7 - (pos & 7))) & 1)
            pos += 1
        self._pos = pos
        return val

    def ue(self) -> int | None:
        zeros = 0
        while True:
            bit = self.read(1)
            if bit is None:
                return None
            if bit == 1:
                break
            zeros += 1
            if zeros > 24:
                return None
        if zeros == 0:
            return 0
        tail = self.read(zeros)
        return None if tail is None else ((1 << zeros) - 1 + tail)

    def se(self) -> int | None:
        code = self.ue()
        if code is None:
            return None
        mag = (code + 1) >> 1
        return mag if (code & 1) else -mag


def _skip_h264_scaling_list(bits: _RbspBitReader, size: int) -> bool:
    last_scale = 8
    next_scale = 8
    for _ in range(size):
        if next_scale != 0:
            delta = bits.se()
            if delta is None:
                return False
            next_scale = (last_scale + delta) % 256
        if next_scale != 0:
            last_scale = next_scale
    return True


def _parse_h264_sps_nalu(nalu: bytes | memoryview) -> tuple[int, int] | None:
    if len(nalu) < 4 or (nalu[0] & 0x80) != 0 or (nalu[0] & 0x1F) != 7:
        return None
    bits = _RbspBitReader(nalu)
    if not bits.skip(8):
        return None
    profile = bits.read(8)
    if profile is None or not bits.skip(16) or bits.ue() is None:
        return None
    chroma_format_idc = 1
    separate_colour_plane_flag = 0
    if profile in _H264_HIGH_PROFILES:
        cf = bits.ue()
        if cf is None or cf > 3:
            return None
        chroma_format_idc = cf
        if chroma_format_idc == 3:
            scp = bits.read(1)
            if scp is None:
                return None
            separate_colour_plane_flag = scp
        if bits.ue() is None or bits.ue() is None or not bits.skip(1):
            return None
        seq_scaling = bits.read(1)
        if seq_scaling is None:
            return None
        if seq_scaling == 1:
            cnt = 8 if chroma_format_idc != 3 else 12
            for idx in range(cnt):
                present = bits.read(1)
                if present is None:
                    return None
                if present == 1 and not _skip_h264_scaling_list(bits, 16 if idx < 6 else 64):
                    return None
    if bits.ue() is None:
        return None
    poc_type = bits.ue()
    if poc_type == 0:
        if bits.ue() is None:
            return None
    elif poc_type == 1:
        if not bits.skip(1) or bits.se() is None or bits.se() is None:
            return None
        cycle_len = bits.ue()
        if cycle_len is None or cycle_len > 255:
            return None
        for _ in range(cycle_len):
            if bits.se() is None:
                return None
    elif poc_type != 2:
        return None
    if bits.ue() is None or not bits.skip(1):
        return None
    w_mbs = bits.ue()
    h_units = bits.ue()
    frames_only = bits.read(1)
    if w_mbs is None or h_units is None or frames_only is None:
        return None
    coded_w = (w_mbs + 1) * 16
    coded_h = (h_units + 1) * 16 * (2 - frames_only)
    if frames_only == 0 and not bits.skip(1):
        return None
    if not bits.skip(1):
        return None
    cropping = bits.read(1)
    if cropping is None:
        return None
    if cropping == 1:
        left, right, top, bottom = bits.ue(), bits.ue(), bits.ue(), bits.ue()
        if left is None or right is None or top is None or bottom is None:
            return None
        chroma_array_type = chroma_format_idc if separate_colour_plane_flag == 0 else 0
        if chroma_array_type == 0:
            crop_unit_x, crop_unit_y = 1, 2 - frames_only
        else:
            sub_w = 2 if chroma_array_type in (1, 2) else 1
            sub_h = 2 if chroma_array_type == 1 else 1
            crop_unit_x, crop_unit_y = sub_w, sub_h * (2 - frames_only)
        crop_x = crop_unit_x * (left + right)
        crop_y = crop_unit_y * (top + bottom)
        if crop_x > _MAX_SPS_CROP_PIXELS or crop_y > _MAX_SPS_CROP_PIXELS:
            return None
        width, height = coded_w - crop_x, coded_h - crop_y
    else:
        width, height = coded_w, coded_h
    return (width, height) if (width > 0 and height > 0) else None


def _parse_h265_sps_nalu(nalu: bytes | memoryview) -> tuple[int, int] | None:
    if len(nalu) < 15 or (nalu[0] & 0x81) != 0 or (nalu[1] & 0xF8) != 0 or ((nalu[0] >> 1) & 0x3F) != 33:
        return None
    bits = _RbspBitReader(nalu)
    if not bits.skip(20):  # 16-bit NAL header + 4-bit sps_video_parameter_set_id
        return None
    max_sub = bits.read(3)
    if max_sub is None or max_sub > 6 or not bits.skip(97):  # temporal_id_nesting_flag + general PTL (88) + level (8)
        return None
    if max_sub > 0:
        prof_pres: list[int] = []
        lvl_pres: list[int] = []
        for _ in range(max_sub):
            pp, lp = bits.read(1), bits.read(1)
            if pp is None or lp is None:
                return None
            prof_pres.append(pp)
            lvl_pres.append(lp)
        if not bits.skip((8 - max_sub) * 2):
            return None
        for idx in range(max_sub):
            if prof_pres[idx] and not bits.skip(88):
                return None
            if lvl_pres[idx] and not bits.skip(8):
                return None
    if bits.ue() is None:
        return None
    chroma_format_idc = bits.ue()
    if chroma_format_idc is None or chroma_format_idc > 3:
        return None
    if chroma_format_idc == 3 and not bits.skip(1):
        return None
    coded_w = bits.ue()
    coded_h = bits.ue()
    conf_win = bits.read(1)
    if coded_w is None or coded_h is None or conf_win is None:
        return None
    if conf_win == 1:
        left, right, top, bottom = bits.ue(), bits.ue(), bits.ue(), bits.ue()
        if left is None or right is None or top is None or bottom is None:
            return None
        sub_w = 2 if chroma_format_idc in (1, 2) else 1
        sub_h = 2 if chroma_format_idc == 1 else 1
        crop_x = sub_w * (left + right)
        crop_y = sub_h * (top + bottom)
        if crop_x > _MAX_SPS_CROP_PIXELS or crop_y > _MAX_SPS_CROP_PIXELS:
            return None
        width, height = coded_w - crop_x, coded_h - crop_y
    else:
        width, height = coded_w, coded_h
    return (width, height) if (width > 0 and height > 0) else None


def _iter_annexb_nalus(payload: bytes | bytearray | memoryview) -> list[tuple[int, int, memoryview]]:
    mv = memoryview(payload)
    matches = list(_START_CODE_RE.finditer(payload))
    out: list[tuple[int, int, memoryview]] = []
    for idx, m in enumerate(matches):
        start = m.start()
        body_start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(payload)
        if body_start < end:
            out.append((start, end, mv[body_start:end]))
    return out


def parse_annexb_sps_size(kind: int, payload: bytes | bytearray | memoryview) -> tuple[int, int] | None:
    """Return cropped coded `(width, height)` from any H.264/H.265 SPS NALU in `payload`, or `None`."""
    if kind not in (WXCM_KIND_H264, WXCM_KIND_H265) or not payload:
        return None
    best: tuple[int, int] | None = None
    for _, _, body in _iter_annexb_nalus(payload):
        parsed = _parse_h264_sps_nalu(body) if kind == WXCM_KIND_H264 else _parse_h265_sps_nalu(body)
        if parsed is not None:
            if best is None or (max(parsed), min(parsed)) >= (max(best), min(best)):
                best = parsed
    return best


def _extract_annexb_config_and_vcl(kind: int, payload: bytes) -> tuple[bytes | None, bool]:
    """Return `(parameter_set_nalus_with_start_codes | None, has_vcl_slice)` for an H.264/H.265 AU."""
    cfg = bytearray()
    has_vcl = False
    for start, end, body in _iter_annexb_nalus(payload):
        hdr = body[0]
        if kind == WXCM_KIND_H264:
            nt = hdr & 0x1F
            if nt in (7, 8):
                cfg.extend(payload[start:end])
            elif 1 <= nt <= 5:
                has_vcl = True
        elif kind == WXCM_KIND_H265:
            nt = (hdr >> 1) & 0x3F
            if nt in (32, 33, 34):
                cfg.extend(payload[start:end])
            elif 0 <= nt <= 31:
                has_vcl = True
    return (bytes(cfg) if cfg else None), has_vcl


class FFmpegVideoDecoder:
    """Async low-latency FFmpeg pipe decoder: WXCM (H.264 / H.265 / JPEG) -> true-aspect I420 (YUV420p)."""

    def __init__(
        self,
        *,
        out_width: int = 720,
        out_height: int = 1280,
        on_frame: Callable[[bytes, int, int, int], Awaitable[None]],
        on_keyframe_needed: Callable[[], Awaitable[None]] | None = None,
        max_pending: int = 6,
        keyframe_cooldown: float = 2.0,
        ffmpeg_path: str | None = None,
    ) -> None:
        self.out_width = max(16, int(out_width) & ~1)
        self.out_height = max(16, int(out_height) & ~1)
        self.on_frame = on_frame
        self.on_keyframe_needed = on_keyframe_needed
        self.max_pending = max(1, int(max_pending))
        self.keyframe_cooldown = float(keyframe_cooldown)
        self.ffmpeg_path = ffmpeg_path or find_ffmpeg()
        self._proc: asyncio.subprocess.Process | None = None
        self._cur_kind: int | None = None
        self._cur_dims: tuple[int, int] | None = None
        self._cur_pad: bool = False
        self._sps_dims: dict[int, tuple[int, int]] = {}
        self._cached_config: dict[int, bytes] = {}
        self._cur_meta: tuple[int, int, float] = (0, 0, 0.0)
        self._rot_queue: deque[tuple[int, int, float]] = deque(maxlen=64)
        self.last_frame_timing: tuple[int, float] = (0, 0.0)  # (wx_timestamp_micros, arrival_monotonic)
        self._primed_frames: int = 0
        self._proc_started_at: float = 0.0
        self._last_stdin_write_at: float = 0.0
        self._accepted_kind: int | None = None
        self._queue: asyncio.Queue[tuple[int, int, bytes, int, float] | None] = asyncio.Queue()
        self._writer_task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._seen_kf = False
        self._need_kf = False
        self._last_kf_req = -1e9
        self._closed = False

    async def _request_kf_maybe(self) -> None:
        if self.on_keyframe_needed is None or self._closed:
            return
        now = time.monotonic()
        if now - self._last_kf_req < self.keyframe_cooldown:
            return
        self._last_kf_req = now
        try:
            await self.on_keyframe_needed()
        except Exception:
            log.debug("Keyframe request callback failed", exc_info=True)

    async def push_packet(
        self,
        kind: int,
        flags: int,
        payload: bytes,
        *,
        discontinuity: bool = False,
        timestamp_micros: int = 0,
    ) -> None:
        if self._closed or not payload or len(payload) > WXCM_MAX_VIDEO_PAYLOAD:
            return
        arrival_at = time.monotonic()
        inter_coded = kind in (WXCM_KIND_H264, WXCM_KIND_H265)
        is_kf = bool(flags & 0x01)
        prev_kind = self._accepted_kind
        if kind != prev_kind:
            self._accepted_kind = kind
            if inter_coded:
                self._seen_kf = False
                self._need_kf = False
            if prev_kind is not None:
                kept: list[tuple[int, int, bytes, int, float] | None] = []
                while not self._queue.empty():
                    try:
                        queued = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if queued is None or queued[0] == kind:
                        kept.append(queued)
                for queued in kept:
                    self._queue.put_nowait(queued)
                if self._proc is not None and self._cur_kind != kind:
                    await self._stop_proc()

        if inter_coded:
            cfg_nalus, has_vcl = _extract_annexb_config_and_vcl(kind, payload)
            if cfg_nalus is not None:
                self._cached_config[kind] = cfg_nalus
                if sps_size := parse_annexb_sps_size(kind, cfg_nalus):
                    self._sps_dims[kind] = sps_size
            if not has_vcl and cfg_nalus is not None:
                return  # Parameter-set-only AU cached for the following VCL slice
            if discontinuity and not is_kf:
                self._need_kf = True
                await self._request_kf_maybe()
                return
            if self._proc is not None and self._proc.returncode is not None:
                self._seen_kf = False
                self._need_kf = True
            if not self._seen_kf and not is_kf:
                self._need_kf = True
                await self._request_kf_maybe()
                return
            if self._queue.qsize() >= self.max_pending:
                self._need_kf = True
                await self._request_kf_maybe()
                return
            if self._need_kf:
                if not is_kf:
                    await self._request_kf_maybe()
                    return
                self._need_kf = False
            if is_kf:
                self._seen_kf = True
        elif self._queue.qsize() >= self.max_pending:
            return  # Drop surplus MJPEG frame without keyframe dance

        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop())
        await self._queue.put((kind, flags, payload, max(0, int(timestamp_micros)), arrival_at))

    async def _ensure_proc(
        self, kind: int, out_w: int, out_h: int, *, pad_canvas: bool = False
    ) -> asyncio.subprocess.Process | None:
        w, h = max(16, int(out_w) & ~1), max(16, int(out_h) & ~1)
        if (
            self._proc is not None
            and self._proc.returncode is None
            and self._cur_kind == kind
            and self._cur_dims == (w, h)
            and self._cur_pad == pad_canvas
        ):
            return self._proc
        await self._stop_proc()
        if not self.ffmpeg_path or self._closed:
            return None
        demuxer = {
            WXCM_KIND_H264: "h264",
            WXCM_KIND_H265: "hevc",
            WXCM_KIND_JPEG: "mjpeg",
        }.get(kind)
        if demuxer is None:
            return None
        if pad_canvas:
            vf = (
                f"scale={w}:{h}:flags=lanczos:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
            )
        else:
            vf = f"scale={w}:{h}:flags=lanczos,format=yuv420p"
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-hide_banner", "-loglevel", "error",
            "-threads", "1",
            "-flags", "low_delay",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-f", demuxer,
            "-i", "pipe:0",
            "-vf", vf,
            "-flush_packets", "1",
            "-f", "rawvideo",
            "-pix_fmt", "yuv420p",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        self._cur_kind = kind
        self._cur_dims = (w, h)
        self._cur_pad = pad_canvas
        self._rot_queue.clear()
        self._primed_frames = 0
        self._proc_started_at = time.monotonic()
        self._last_stdin_write_at = 0.0
        self._reader_task = asyncio.create_task(self._reader_loop(proc, w, h))
        self._stderr_task = asyncio.create_task(_drain_ffmpeg_stderr(proc, f"video-decoder({demuxer})"))
        return proc

    async def _writer_loop(self) -> None:
        try:
            while not self._closed:
                item = await self._queue.get()
                if item is None:
                    break
                kind, flags, payload, wx_ts_us, arr_at = item
                if self._accepted_kind is not None and kind != self._accepted_kind:
                    continue
                if kind == WXCM_KIND_JPEG:
                    if self._proc is not None:
                        await self._stop_proc()
                    rot = wxcm_flag_to_rotation(flags)
                    try:
                        dec_jpg = await asyncio.to_thread(_decode_jpeg_to_i420, payload, self.out_width, self.out_height)
                    except Exception:
                        dec_jpg = None
                    if dec_jpg is not None and not self._closed:
                        i420, jw, jh = dec_jpg
                        self.last_frame_timing = (wx_ts_us, arr_at)
                        await self.on_frame(i420, jw, jh, rot)
                    continue
                if (
                    kind in (WXCM_KIND_H264, WXCM_KIND_H265)
                    and (self._proc is None or self._proc.returncode is not None)
                    and not (flags & 0x01)
                ):
                    self._seen_kf = False
                    self._need_kf = True
                    await self._request_kf_maybe()
                    continue
                rot = wxcm_flag_to_rotation(flags) if kind in (WXCM_KIND_H264, WXCM_KIND_H265) else 0
                pkt_cfg: bytes | None = None
                if kind in (WXCM_KIND_H264, WXCM_KIND_H265):
                    pkt_cfg, _ = _extract_annexb_config_and_vcl(kind, payload)
                    if pkt_cfg is not None:
                        self._cached_config[kind] = pkt_cfg
                        if pkt_sps := parse_annexb_sps_size(kind, pkt_cfg):
                            self._sps_dims[kind] = pkt_sps
                sps_dims = self._sps_dims.get(kind)
                if sps_dims is not None:
                    dec_w, dec_h = fit_even_dims(sps_dims[0], sps_dims[1], self.out_width, self.out_height)
                    pad_canvas = False
                    if (
                        self._proc is not None
                        and self._proc.returncode is None
                        and self._cur_kind == kind
                        and self._cur_dims is not None
                        and (dec_w, dec_h) != self._cur_dims
                        and not (flags & 0x01)
                    ):
                        dec_w, dec_h = self._cur_dims
                        pad_canvas = self._cur_pad
                else:
                    dec_w, dec_h = self.out_width, self.out_height
                    pad_canvas = True
                proc = await self._ensure_proc(kind, dec_w, dec_h, pad_canvas=pad_canvas)
                if proc is None or proc.stdin is None:
                    continue
                if self._accepted_kind is not None and kind != self._accepted_kind:
                    await self._stop_proc()
                    continue
                if kind in (WXCM_KIND_H264, WXCM_KIND_H265) and self._primed_frames >= 1:
                    earliest = self._last_stdin_write_at + _DECODER_BURST_AU_GAP_SECONDS
                    if self._primed_frames == 1:
                        earliest = max(earliest, self._proc_started_at + _DECODER_STARTUP_SETTLE_SECONDS)
                    wait_s = earliest - time.monotonic()
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)
                        if (
                            self._closed
                            or (self._accepted_kind is not None and kind != self._accepted_kind)
                            or self._proc is not proc
                            or proc.stdin is None
                            or proc.returncode is not None
                        ):
                            continue
                if self._primed_frames == 0 and pkt_cfg is None and (cached_cfg := self._cached_config.get(kind)):
                    payload = cached_cfg + payload
                meta = (rot, wx_ts_us, arr_at)
                self._cur_meta = meta
                self._rot_queue.append(meta)
                # Append an ITU-T Access Unit Delimiter (H.264 NAL 9 / HEVC NAL 35) + 4 trailing zero bytes
                # so libavcodec's raw h264/hevc parser closes and decodes this AU immediately with zero frame lag.
                # Prime frame #0 to 32 KiB and frames #1..2 to 4 KiB so FFmpeg exits startup probing even when a short
                # 3-packet burst coalesces inside a Linux pipe2 buffer; steady-state frames (#3+) add only 4 zero bytes.
                aud = b"\x00\x00\x00\x01\x09\xf0" if kind == WXCM_KIND_H264 else b"\x00\x00\x00\x01\x46\x01\x50"
                framed = payload + aud
                if self._primed_frames == 0:
                    pad = b"\x00" * max(4, _INITIAL_AVIO_PRIME_BYTES - len(framed))
                elif self._primed_frames < _STARTUP_PRIME_FRAMES:
                    pad = b"\x00" * max(4, _RAW_READ_CHUNK_BYTES - len(framed))
                else:
                    pad = b"\x00" * max(4, _STEADY_READ_CHUNK_BYTES - len(framed))
                self._primed_frames += 1
                try:
                    proc.stdin.write(framed + pad)
                    await proc.stdin.drain()
                    self._last_stdin_write_at = time.monotonic()
                except (ConnectionError, BrokenPipeError, OSError):
                    if kind in (WXCM_KIND_H264, WXCM_KIND_H265):
                        self._seen_kf = False
                        self._need_kf = True
                    await self._stop_proc()
                    if kind in (WXCM_KIND_H264, WXCM_KIND_H265):
                        await self._request_kf_maybe()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("VoIP video decoder writer failed: %s", e)
        finally:
            if self._writer_task is asyncio.current_task():
                self._writer_task = None

    async def _reader_loop(self, proc: asyncio.subprocess.Process, width: int, height: int) -> None:
        frame_bytes = width * height * 3 // 2
        assert proc.stdout is not None
        try:
            while not self._closed:
                raw = await proc.stdout.readexactly(frame_bytes)
                if self._closed or self._proc is not proc or (
                    self._accepted_kind is not None and self._cur_kind != self._accepted_kind
                ):
                    break
                frame_rot, wx_ts_us, arr_at = self._rot_queue.popleft() if self._rot_queue else self._cur_meta
                self.last_frame_timing = (wx_ts_us, arr_at)
                await self.on_frame(raw, width, height, frame_rot)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            if not self._closed and self._proc is proc and self._cur_kind in (WXCM_KIND_H264, WXCM_KIND_H265):
                self._seen_kf = False
                self._need_kf = True
                await self._request_kf_maybe()
        except asyncio.CancelledError:
            raise

    async def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        self._cur_dims = None
        self._cur_pad = False
        reader, self._reader_task = self._reader_task, None
        err_t, self._stderr_task = self._stderr_task, None
        current = asyncio.current_task()
        for t in (reader, err_t):
            if t is not None and not t.done() and t is not current:
                t.cancel()
        try:
            await _terminate_proc(proc)
        finally:
            for t in (reader, err_t):
                if t is not None and t is not current:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await t

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(asyncio.QueueFull):
            self._queue.put_nowait(None)
        writer, self._writer_task = self._writer_task, None
        if writer is not None and not writer.done() and writer is not asyncio.current_task():
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await writer
        await self._stop_proc()


def _video_bitrate_kbps(width: int, height: int) -> int:
    long_e = max(64, max(width, height))
    short_e = max(64, min(width, height))
    if long_e <= 640 and short_e <= 480:
        return 600
    return max(600, min(3375, (long_e * short_e * 500) // (640 * 480)))


def _clamp_oriented_dims(width: int, height: int, long_cap: int, short_cap: int) -> tuple[int, int]:
    w = max(64, int(width))
    h = max(64, int(height))
    if w >= h:
        return min(long_cap, w), min(short_cap, h)
    return min(short_cap, w), min(long_cap, h)


_ENCODER_RESTART_DEBOUNCE_SECONDS = 1.0
_ENCODER_PIPE_READ_BYTES = 262144


class FFmpegVideoEncoder:
    """Async low-latency FFmpeg pipe encoder: ntgcalls raw I420 -> WXCM Annex-B H.264 or upright MJPEG."""

    def __init__(
        self,
        *,
        codec: str = "h264",
        max_width: int = 1280,
        max_height: int = 720,
        max_fps: int = 20,
        bitrate_kbps: int | None = None,
        on_packet: Callable[[int, int, bytes], Awaitable[None]],
        ffmpeg_path: str | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path or find_ffmpeg()
        want = str(codec or "h264").strip().lower()
        if want == "h264" and not ffmpeg_supports_libx264(self.ffmpeg_path):
            want = "jpeg"
        self.codec = "h264" if want == "h264" else "jpeg"
        if self.codec == "jpeg":
            self.max_width, self.max_height = _clamp_oriented_dims(max_width, max_height, 640, 480)
            self.max_fps = min(15, max(5, int(max_fps)))
        else:
            self.max_width, self.max_height = _clamp_oriented_dims(max_width, max_height, 1920, 1080)
            self.max_fps = min(24, max(5, int(max_fps)))
        self.bitrate_kbps = bitrate_kbps
        self.on_packet = on_packet

        self._proc: asyncio.subprocess.Process | None = None
        self._proc_sig: tuple[int, int, int] | None = None  # (src_w, src_h, rot_for_filter)
        self._cur_meta: tuple[int, float] = (0, 0.0)
        self._rot_queue: deque[tuple[int, float]] = deque(maxlen=64)
        self.last_packet_capture_at: float = 0.0
        self._force_kf = False
        self._awaiting_idr = False
        self._limits_dirty = False
        self._last_restart_at: float = -1e9
        self._latest: tuple[bytes, int, int, int, float] | None = None
        self._wakeup = asyncio.Event()
        self._writer_task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._closed = False

    def force_keyframe(self) -> None:
        """Force the next encoded H.264 output frame to be an SPS+PPS+IDR keyframe."""
        if self.codec == "h264" and not self._awaiting_idr:
            self._force_kf = True

    def update_limits(
        self,
        *,
        codec: str | None = None,
        max_width: int | None = None,
        max_height: int | None = None,
        max_fps: int | None = None,
        bitrate_kbps: int | None = None,
    ) -> None:
        changed = False
        if codec is not None:
            want = "h264" if (codec == "h264" and ffmpeg_supports_libx264(self.ffmpeg_path)) else "jpeg"
            if want != self.codec:
                self.codec = want
                changed = True
        long_cap, short_cap, cap_fps = (640, 480, 15) if self.codec == "jpeg" else (1920, 1080, 24)
        if max_width is not None or max_height is not None or codec is not None:
            cand_w = int(max_width) if max_width is not None else self.max_width
            cand_h = int(max_height) if max_height is not None else self.max_height
            nw, nh = _clamp_oriented_dims(cand_w, cand_h, long_cap, short_cap)
            if (nw, nh) != (self.max_width, self.max_height):
                self.max_width, self.max_height = nw, nh
                changed = True
        if max_fps is not None:
            nf = min(cap_fps, max(5, int(max_fps)))
            if nf != self.max_fps:
                self.max_fps = nf
                changed = True
        if bitrate_kbps is not None and bitrate_kbps != self.bitrate_kbps:
            self.bitrate_kbps = bitrate_kbps
            changed = True
        if changed:
            self._limits_dirty = True
            self._force_kf = True

    def submit_i420(self, data: bytes, width: int, height: int, rotation_deg: int = 0) -> None:
        if self._closed or width <= 0 or height <= 0:
            return
        expected = width * height + 2 * ((width + 1) // 2) * ((height + 1) // 2)
        if len(data) < expected:
            return
        if len(data) > expected:
            data = data[:expected]
        # Latest-frame slot: overwrite any unconsumed frame so slow encoding never accumulates multi-second lag.
        self._latest = (data, int(width), int(height), int(rotation_deg) % 360, time.monotonic())
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop())
        self._wakeup.set()

    async def push_i420(self, data: bytes, width: int, height: int, rotation_deg: int = 0) -> None:
        self.submit_i420(data, width, height, rotation_deg)

    async def _ensure_proc(self, src_w: int, src_h: int, rotation_deg: int) -> asyncio.subprocess.Process | None:
        # H.264 signals rotation via WXCM header flags (zero pixel transpose); JPEG rotates pixels upright.
        filter_rot = rotation_deg if self.codec == "jpeg" else 0
        sig = (src_w, src_h, filter_rot)
        now = time.monotonic()
        want_kf_restart = (
            self._force_kf
            and not self._awaiting_idr
            and (self._limits_dirty or (now - self._last_restart_at) >= _ENCODER_RESTART_DEBOUNCE_SECONDS)
        )
        if (
            not want_kf_restart
            and not self._limits_dirty
            and self._proc is not None
            and self._proc.returncode is None
            and self._proc_sig == sig
        ):
            return self._proc
        self._force_kf = False
        self._limits_dirty = False
        await self._stop_proc()
        if not self.ffmpeg_path or self._closed:
            return None

        filters: list[str] = []
        post_w, post_h = src_w, src_h
        if filter_rot == 90:
            filters.append("transpose=1")
            post_w, post_h = src_h, src_w
        elif filter_rot == 270:
            filters.append("transpose=2")
            post_w, post_h = src_h, src_w
        elif filter_rot == 180:
            filters.append("hflip,vflip")

        enc_w, enc_h = fit_even_dims(post_w, post_h, self.max_width, self.max_height)
        if (enc_w, enc_h) != (post_w, post_h):
            filters.append(f"scale={enc_w}:{enc_h}:flags=lanczos")

        cmd = [
            self.ffmpeg_path,
            "-hide_banner", "-loglevel", "error",
            "-probesize", "32",
            "-analyzeduration", "0",
            "-f", "rawvideo",
            "-pix_fmt", "yuv420p",
            "-s", f"{src_w}x{src_h}",
            "-r", str(self.max_fps),
            "-i", "pipe:0",
        ]
        if filters:
            cmd.extend(["-vf", ",".join(filters)])

        if self.codec == "h264":
            kbps = int(self.bitrate_kbps or _video_bitrate_kbps(enc_w, enc_h))
            gop = max(10, self.max_fps * 2)
            cmd.extend([
                "-c:v", "libx264",
                "-threads", "1",
                "-preset", "veryfast",
                "-tune", "zerolatency",
                "-profile:v", "high",
                "-crf", "20",
                "-g", str(gop),
                "-keyint_min", str(self.max_fps),
                "-maxrate", f"{kbps}k",
                "-bufsize", f"{kbps}k",
                "-x264-params", "sliced-threads=0:aud=1:repeat-headers=1:bframes=0",
                "-flush_packets", "1",
                "-f", "h264",
                "pipe:1",
            ])
        else:
            cmd.extend([
                "-c:v", "mjpeg",
                "-threads", "1",
                "-q:v", "4",
                "-flush_packets", "1",
                "-f", "image2pipe",
                "pipe:1",
            ])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        self._proc_sig = sig
        self._awaiting_idr = self.codec == "h264"
        self._rot_queue.clear()
        self._last_restart_at = time.monotonic()
        self._reader_task = asyncio.create_task(self._reader_loop(proc, self.codec))
        self._stderr_task = asyncio.create_task(_drain_ffmpeg_stderr(proc, f"video-encoder({self.codec})"))
        return proc

    def _can_scale_into_running_proc(self, src_w: int, src_h: int, rotation_deg: int) -> tuple[int, int] | None:
        if (
            self._limits_dirty
            or self._proc is None
            or self._proc.returncode is not None
            or self._proc_sig is None
        ):
            return None
        if (
            self._force_kf
            and not self._awaiting_idr
            and (time.monotonic() - self._last_restart_at) >= _ENCODER_RESTART_DEBOUNCE_SECONDS
        ):
            return None
        filter_rot = rotation_deg if self.codec == "jpeg" else 0
        pw, ph, prot = self._proc_sig
        if prot != filter_rot or (src_w, src_h) == (pw, ph):
            return None
        if (src_w >= src_h) != (pw >= ph):
            return None
        # Reuse running FFmpeg pipe when WebRTC dynamically steps resolution at the same aspect ratio (<=3% diff)
        if abs(src_w * ph - pw * src_h) <= max(1, pw * ph) * 3 // 100:
            return pw, ph
        return None

    async def _writer_loop(self) -> None:
        last_sent = 0.0
        try:
            while not self._closed:
                await self._wakeup.wait()
                self._wakeup.clear()
                if self._closed:
                    break
                item = self._latest
                self._latest = None
                if item is None:
                    continue
                min_interval = 1.0 / max(1, self.max_fps)
                now = time.monotonic()
                wait = min_interval - (now - last_sent)
                if wait > 0.002:
                    await asyncio.sleep(wait)
                    if self._latest is not None:
                        item = self._latest
                        self._latest = None
                raw, sw, sh, rot, cap_at = item
                scale_target = self._can_scale_into_running_proc(sw, sh, rot)
                if scale_target is not None:
                    tw, th = scale_target
                    raw = await asyncio.to_thread(_scale_i420_planar, raw, sw, sh, tw, th)
                    sw, sh = tw, th
                proc = await self._ensure_proc(sw, sh, rot)
                if proc is None or proc.stdin is None:
                    continue
                self._cur_meta = (rot, cap_at)
                self._rot_queue.append((rot, cap_at))
                try:
                    proc.stdin.write(raw)
                    await proc.stdin.drain()
                    last_sent = time.monotonic()
                except (ConnectionError, BrokenPipeError, OSError):
                    await self._stop_proc()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("VoIP video encoder writer failed: %s", e)
        finally:
            if self._writer_task is asyncio.current_task():
                self._writer_task = None

    async def _emit_packet(self, kind: int, flags: int, payload: bytes) -> None:
        if payload and len(payload) <= WXCM_MAX_VIDEO_PAYLOAD and not self._closed:
            await self.on_packet(kind, flags, payload)

    def _pop_frame_rot(self) -> int:
        rot, cap_at = self._rot_queue.popleft() if self._rot_queue else self._cur_meta
        self.last_packet_capture_at = cap_at
        return rot

    async def _reader_loop(self, proc: asyncio.subprocess.Process, codec: str) -> None:
        assert proc.stdout is not None
        read_task: asyncio.Task[bytes] | None = None
        try:
            if codec == "h264":
                splitter = AnnexBSplitter()
                read_task = asyncio.create_task(proc.stdout.read(_ENCODER_PIPE_READ_BYTES))
                while not self._closed and self._proc is proc:
                    chunk = await read_task
                    if not chunk:
                        read_task = None
                        if not self._closed and self._proc is proc:
                            for au, is_kf in splitter.flush():
                                if is_kf:
                                    self._awaiting_idr = False
                                fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._pop_frame_rot())
                                await self._emit_packet(WXCM_KIND_H264, fl, au)
                        break
                    for au, is_kf in splitter.feed(chunk):
                        if is_kf:
                            self._awaiting_idr = False
                        fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._pop_frame_rot())
                        await self._emit_packet(WXCM_KIND_H264, fl, au)
                    # Start next read without cancelling (safe on Windows Proactor IOCP & Linux epoll).
                    # Full >=32 KiB pipe chunks (libavformat IO_BUFFER_SIZE = 32768 multi-write IDRs) loop directly
                    # to await read_task; smaller chunks enter a short I/O wait (4ms P-frame / 12ms <32 KiB IDR) so
                    # Linux epoll coalesces any split pipe write without a 30ms per-frame penalty.
                    read_task = asyncio.create_task(proc.stdout.read(_ENCODER_PIPE_READ_BYTES))
                    if len(chunk) < _INITIAL_AVIO_PRIME_BYTES:
                        done, _ = await asyncio.wait(
                            {read_task},
                            timeout=0.012 if splitter.pending_is_idr() else 0.004,
                        )
                        if not done and not self._closed and self._proc is proc:
                            for au, is_kf in splitter.flush_if_vcl():
                                if is_kf:
                                    self._awaiting_idr = False
                                fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._pop_frame_rot())
                                await self._emit_packet(WXCM_KIND_H264, fl, au)
            else:
                jpg_splitter = MjpegSplitter()
                while not self._closed and self._proc is proc:
                    chunk = await proc.stdout.read(_ENCODER_PIPE_READ_BYTES)
                    if not chunk:
                        break
                    for jpg in jpg_splitter.feed(chunk):
                        self._pop_frame_rot()
                        await self._emit_packet(WXCM_KIND_JPEG, 0, jpg)
        except (ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            if read_task is not None and not read_task.done():
                read_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await read_task

    async def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        self._proc_sig = None
        self._awaiting_idr = False
        reader, self._reader_task = self._reader_task, None
        err_t, self._stderr_task = self._stderr_task, None
        current = asyncio.current_task()
        for t in (reader, err_t):
            if t is not None and not t.done() and t is not current:
                t.cancel()
        try:
            await _terminate_proc(proc)
        finally:
            for t in (reader, err_t):
                if t is not None and t is not current:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await t

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._wakeup.set()
        writer, self._writer_task = self._writer_task, None
        if writer is not None and not writer.done() and writer is not asyncio.current_task():
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await writer
        await self._stop_proc()


# ---------------------------------------------------------------------------
# Live WeChat <-> ntgcalls P2P Media Session
# ---------------------------------------------------------------------------

CONNECT_TIMEOUT_SECONDS = 45.0
OUTGOING_CONNECT_TIMEOUT_SECONDS = 90.0
MEDIA_CLOSE_GRACE_SECONDS = 5.0
ENDING_MEDIA_GRACE_SECONDS = 5.0
INITIAL_KEYFRAME_WAIT_SECONDS = 0.35
KEYFRAME_REQ_COOLDOWN = 2.0
VIDEO_WS_MAX_BUFFER = 64 * 1024


def _find_audio_send_track(ready: dict) -> dict:
    tracks = ready.get("sendTracks")
    if isinstance(tracks, list):
        for t in tracks:
            if isinstance(t, dict) and t.get("media") == "audio" and t.get("direction") == "send":
                return t
    return {}


def _find_video_send_track(ready: dict) -> dict | None:
    tracks = ready.get("sendTracks")
    if isinstance(tracks, list):
        for t in tracks:
            if isinstance(t, dict) and t.get("media") == "video" and t.get("direction") == "send":
                return t
    return None


class VoipCallSession:
    """Owns one `wx.call_media()` socket and bridges bidirectional 16 kHz PCM / mixer / 1v1 & group video to `NTgCalls`."""

    def __init__(
        self,
        bridge: Any,
        entry: dict,
        owner_token: str,
        readied: bool,
        *,
        user_id: int,
        ntg_mod: Any,
        ntg: Any,
        is_video: bool = False,
        video_capable: bool | None = None,
        video_codec: str = "h264",
        tg_video_width: int = 720,
        tg_video_height: int = 1280,
        tg_video_fps: int = 20,
    ) -> None:
        self.bridge = bridge
        self.entry = entry
        self.call_id: str = entry["call_id"]
        self.owner_token = owner_token
        self.readied = bool(readied)
        self.user_id = int(user_id)
        self.ntg_mod = ntg_mod
        self.ntg = ntg
        self.is_conference = entry.get("kind") == "conference"
        self.camera_enabled = bool(is_video)
        self.is_video = bool(is_video) if video_capable is None else bool(is_video or video_capable)
        self.preferred_video_codec = "h264" if video_codec == "h264" else "jpeg"
        self.tg_video_width = int(tg_video_width)
        self.tg_video_height = int(tg_video_height)
        self.tg_video_fps = int(tg_video_fps)

        self.media = None
        afmt = getattr(bridge, "_calls_audio_format", None) or {}
        self.rate = int(afmt.get("sampleRate") or 16000)
        self.frame = max(1, self.rate * int(afmt.get("frameMs") or 20) // 1000)
        self.ntg_frame = ntg_audio_frame_samples(self.rate)
        self.send_track: int | None = None
        self.send_gen: int | None = None
        self._tx_seq = 0
        self._tx_samples = 0
        self._tx_last_ts = -1
        self._tx_last_sample = 0
        self._tx_had_drop = False
        self._rx_audio_ts_ms = 0

        self._rx_slicer = PcmFrameSlicer(frame_bytes=self.ntg_frame * 2)
        self._tx_slicer = PcmFrameSlicer(frame_bytes=self.frame * 2)
        self._tx_trimmer = UplinkBacklogTrimmer(
            sample_rate=self.rate,
            soft_ms=VOIP_TX_SOFT_MS,
            hard_ms=VOIP_TX_HARD_MS,
            jitter_grace_ms=VOIP_TX_JITTER_GRACE_MS,
        )
        # Use adaptive jitter buffering + continuous 10ms keepalive pump for BOTH 1v1 and conference calls so
        # ntgcalls's 60ms Opus packetizer never traps tail syllables or triggers NetEq Expand/FastAccelerate.
        self._mixer: ConferenceAudioMixer | None = ConferenceAudioMixer(
            sample_rate=self.rate,
            frame_samples=self.ntg_frame,
            start_buffer_ms=VOIP_RX_START_BUFFER_MS,
        )
        self._tx_audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=128)
        self._tx_audio_task: asyncio.Task | None = None
        self._mixer_task: asyncio.Task | None = None
        self.bridge_loop: asyncio.AbstractEventLoop | None = None
        self.media_loop: asyncio.AbstractEventLoop | None = None
        self._media_main_task: asyncio.Task | None = None
        self._media_thread: threading.Thread | None = None
        self._media_thread_done: asyncio.Future[None] | None = None

        self._video_decoder: FFmpegVideoDecoder | None = None
        self._conf_video_decoders: dict[int, FFmpegVideoDecoder] = {}
        self._conf_tiles: dict[int, dict[str, Any]] = {}
        self._conf_unwatched_tracks: set[int] = set()
        self._conf_grid_last_emit_at: float = 0.0
        self._conf_grid_flush_task: asyncio.Task | None = None
        self._conf_video_ever_received: bool = False
        self._video_encoder: FFmpegVideoEncoder | None = None
        self.video_send_track: int | None = None
        self.video_send_gen: int | None = None
        self.video_send_format: dict | None = None
        self.video_send_active: bool = False
        self._video_started_key: tuple[int, int] | None = None
        self._av_tx_origin: float | None = None
        self._tx_clock_us: int = 0
        self._vtx_seq = 0
        self._vtx_started_at = time.monotonic()
        self._vtx_last_ts = -1
        self._tx_need_kf = False
        self._tx_last_kf_req = 0.0
        self.video_rx_tracks: dict[int, dict] = {}
        self._rx_seen_kf: set[int] = set()
        self._rx_last_kf_req: dict[int, float] = {}
        self._initial_kf_tasks: dict[int, asyncio.Task] = {}
        self._rx_audio_wx_ref: tuple[float, float] | None = None  # (audio_end_wx_ms, playout_wall_monotonic)
        self._rx_video_sync_queue: deque[tuple[float, bytes, int, int, int]] = deque(maxlen=8)
        self._rx_video_sync_wakeup = asyncio.Event()
        self._rx_video_sync_task: asyncio.Task | None = None

        self.muted = False
        self._desired_muted: bool | None = None
        self._desired_cam: bool | None = None
        self._ctrl_lock = asyncio.Lock()
        self._remote_capture_cam_on: bool = bool(is_video)
        self._saw_remote_mic = False
        self._saw_remote_cam = False
        self.changed = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.ending_task: asyncio.Task | None = None
        self.closed = False

    @staticmethod
    def _uses_real_wechat_call_media(wx_client: Any) -> bool:
        cm = getattr(wx_client, "call_media", None)
        raw_fn = getattr(cm, "__func__", None)
        return raw_fn is not None and raw_fn is getattr(WeChatClient, "call_media", None)

    def _next_audio_capture_ts_ms(self) -> int:
        now_ms = int(time.monotonic() * 1000)
        if self._rx_audio_ts_ms <= 0 or abs(now_ms - self._rx_audio_ts_ms) > 120:
            self._rx_audio_ts_ms = now_ms
        else:
            self._rx_audio_ts_ms += NTG_AUDIO_FRAME_MS
        return self._rx_audio_ts_ms

    def enqueue_ntg_frames(self, device: int, copied_frames: list[tuple[bytes, int, int, int]]) -> None:
        """Event-loop callback delivering thread-copied `(raw_bytes, width, height, rotation)` tuples from `NTgCalls`."""
        if self.closed or self.entry.get("terminal"):
            return
        mloop = self.media_loop
        if mloop is not None:
            try:
                cur_loop = asyncio.get_running_loop()
            except RuntimeError:
                cur_loop = None
            if cur_loop is not mloop:
                if not mloop.is_closed():
                    with contextlib.suppress(RuntimeError):
                        mloop.call_soon_threadsafe(self.enqueue_ntg_frames, device, copied_frames)
                return
        dev = int(device)
        if dev == int(self.ntg_mod.StreamDevice.MICROPHONE):
            if self.muted or self.media is None:
                return
            for raw, _, _, _ in copied_frames:
                if raw:
                    if self._tx_audio_queue.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            self._tx_audio_queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        self._tx_audio_queue.put_nowait(raw)
        elif dev == int(self.ntg_mod.StreamDevice.CAMERA):
            if not self.is_video or not self.camera_enabled or self.media is None or self._video_encoder is None:
                return
            raw, w, h, rot = copied_frames[-1]
            if raw and w > 0 and h > 0:
                self._video_encoder.submit_i420(raw, w, h, rot)

    def note_remote_source_change(self, remote_src: Any) -> bool:
        """Record latest desired mic/camera toggle on event-loop thread; returns True if async sync is needed."""
        if self.closed or self.entry.get("terminal"):
            return False
        dev = int(getattr(remote_src, "device", -1))
        st = int(getattr(remote_src, "state", -1))
        ssrc = int(getattr(remote_src, "ssrc", 0) or 0)
        active_val = int(self.ntg_mod.StreamStatus.ACTIVE)
        if dev == int(self.ntg_mod.StreamDevice.MICROPHONE):
            if ssrc == 0 and not self._saw_remote_mic:
                return False
            self._saw_remote_mic = True
            self._desired_muted = st != active_val
            return True
        if dev == int(self.ntg_mod.StreamDevice.CAMERA) and self.is_video:
            if ssrc == 0 and not self._saw_remote_cam:
                return False
            self._saw_remote_cam = True
            self._desired_cam = st == active_val
            return True
        return False

    async def sync_remote_controls(self) -> None:
        async with self._ctrl_lock:
            while not self.closed and not self.entry.get("terminal"):
                sock = getattr(self.bridge, "_calls_sock", None)
                if self._desired_muted is not None and self._desired_muted != self.muted:
                    want_muted = self._desired_muted
                    self.muted = want_muted
                    if sock is not None and not sock.closed:
                        with contextlib.suppress(Exception):
                            await sock.command({"type": "call.mute", "callId": self.call_id, "muted": want_muted})
                    continue
                if self.is_video and self._desired_cam is not None and self._desired_cam != self.camera_enabled:
                    want_cam = self._desired_cam
                    self.camera_enabled = want_cam
                    if sock is not None and not sock.closed:
                        with contextlib.suppress(Exception):
                            await sock.command({"type": "call.camera", "callId": self.call_id, "enabled": want_cam})
                    if want_cam:
                        await self._resume_video_send_threadsafe()
                    continue
                break

    async def _resume_video_send_on_media_loop(self) -> None:
        if self._video_encoder is not None:
            self._video_encoder.force_keyframe()
        await self._start_video_send()

    async def _resume_video_send_threadsafe(self) -> None:
        mloop = self.media_loop
        if mloop is not None and mloop is not asyncio.get_running_loop():
            if not mloop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(self._resume_video_send_on_media_loop(), mloop)
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(fut)
            return
        await self._resume_video_send_on_media_loop()

    async def _bridge_sock_command(self, payload: dict, *, min_proto: int = 0) -> None:
        async def _send_on_bridge() -> None:
            csock = getattr(self.bridge, "_calls_sock", None)
            if csock is None or csock.closed:
                return
            if min_proto and getattr(csock, "protocol_version", 3) < min_proto:
                return
            with contextlib.suppress(Exception):
                await csock.command(payload)

        bloop = self.bridge_loop
        if bloop is not None and bloop is not asyncio.get_running_loop():
            if not bloop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(_send_on_bridge(), bloop)
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(fut)
            return
        await _send_on_bridge()

    async def on_remote_source_change(self, remote_src: Any) -> None:
        if self.note_remote_source_change(remote_src):
            await self.sync_remote_controls()

    async def sync_remote_camera_capture(self, enabled: bool) -> None:
        """Update `NTgCalls` CAPTURE video source when the remote WeChat peer enables/disables their camera."""
        if not self.is_video or self.closed or self.entry.get("terminal"):
            return
        mloop = self.media_loop
        if mloop is not None and mloop is not asyncio.get_running_loop():
            if not mloop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(self.sync_remote_camera_capture(enabled), mloop)
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(fut)
            return
        want = bool(enabled)
        if not want:
            self._rx_video_sync_queue.clear()
        if want == self._remote_capture_cam_on:
            return
        self._remote_capture_cam_on = want
        mic_desc = self.ntg_mod.AudioDescription(self.ntg_mod.MediaSource.EXTERNAL, self.rate, 1, "external", True)
        cam_cap = (
            self.ntg_mod.VideoDescription(
                self.ntg_mod.MediaSource.EXTERNAL,
                self.tg_video_width,
                self.tg_video_height,
                self.tg_video_fps,
                "external",
                True,
            )
            if want
            else None
        )
        with contextlib.suppress(Exception):
            await self.ntg.set_stream_sources(
                self.user_id,
                self.ntg_mod.StreamMode.CAPTURE,
                make_ntg_media_description(self.ntg_mod, microphone=mic_desc, camera=cam_cap),
            )

    async def on_remote_camera_or_participants_changed(self) -> None:
        """Sync remote camera state from WeChat (1v1 `remote_camera` or conference per-participant cameras)."""
        if not self.is_video or self.closed or self.entry.get("terminal"):
            return
        if not self.is_conference:
            await self.sync_remote_camera_capture(self.entry.get("remote_camera") is not False)
            return
        mloop = self.media_loop
        if mloop is not None and mloop is not asyncio.get_running_loop():
            if not mloop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(self.on_remote_camera_or_participants_changed(), mloop)
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(fut)
            return
        await self._sync_conf_video_tracks()

    async def _reconfigure_ntg_audio_rate(self) -> None:
        """Re-apply `CAPTURE` and `PLAYBACK` stream descriptions when `media.ready` changes `sampleRate`."""
        if self.closed or self.entry.get("terminal"):
            return
        mic_cap = self.ntg_mod.AudioDescription(self.ntg_mod.MediaSource.EXTERNAL, self.rate, 1, "external", True)
        mic_play = self.ntg_mod.AudioDescription(self.ntg_mod.MediaSource.EXTERNAL, self.rate, 1, "external", True)
        cam_cap = (
            self.ntg_mod.VideoDescription(
                self.ntg_mod.MediaSource.EXTERNAL,
                self.tg_video_width,
                self.tg_video_height,
                self.tg_video_fps,
                "external",
                True,
            )
            if (self.is_video and self._remote_capture_cam_on)
            else None
        )
        cam_play = (
            self.ntg_mod.VideoDescription(
                self.ntg_mod.MediaSource.EXTERNAL,
                0,
                0,
                0,
                "external",
                True,
            )
            if self.is_video
            else None
        )
        with contextlib.suppress(Exception):
            await self.ntg.set_stream_sources(
                self.user_id,
                self.ntg_mod.StreamMode.CAPTURE,
                make_ntg_media_description(self.ntg_mod, microphone=mic_cap, camera=cam_cap),
            )
            await self.ntg.set_stream_sources(
                self.user_id,
                self.ntg_mod.StreamMode.PLAYBACK,
                make_ntg_media_description(self.ntg_mod, microphone=mic_play, camera=cam_play),
            )

    async def _run_connected_media(self) -> None:
        sock, ready = await self.bridge.wx.call_media(
            self.call_id, self.bridge._calls_client_id, self.owner_token
        )
        self.media = sock
        send = _find_audio_send_track(ready)
        fmt = send.get("format") or self.bridge._calls_audio_format
        if int(fmt.get("channels") or 1) != 1:
            raise ValueError(f"Unsupported call audio format: {fmt}")
        new_rate = int(fmt.get("sampleRate") or 16000)
        new_frame = max(1, new_rate * int(fmt.get("frameMs") or 20) // 1000)
        if (new_rate, new_frame) != (self.rate, self.frame):
            rate_changed = new_rate != self.rate
            self.rate, self.frame = new_rate, new_frame
            self.ntg_frame = ntg_audio_frame_samples(self.rate)
            self._rx_slicer = PcmFrameSlicer(frame_bytes=self.ntg_frame * 2)
            self._tx_slicer = PcmFrameSlicer(frame_bytes=self.frame * 2)
            self._tx_trimmer = UplinkBacklogTrimmer(
                sample_rate=self.rate,
                soft_ms=VOIP_TX_SOFT_MS,
                hard_ms=VOIP_TX_HARD_MS,
                jitter_grace_ms=VOIP_TX_JITTER_GRACE_MS,
            )
            self._mixer = ConferenceAudioMixer(
                sample_rate=self.rate,
                frame_samples=self.ntg_frame,
                start_buffer_ms=VOIP_RX_START_BUFFER_MS,
            )
            if rate_changed:
                await self._reconfigure_ntg_audio_rate()

        self.send_track = send.get("id")
        self.send_gen = send.get("generation")
        vsend = _find_video_send_track(ready)
        if vsend is not None:
            self.video_send_track = vsend.get("id")
            self.video_send_gen = vsend.get("generation")
            self.video_send_format = vsend.get("format") if isinstance(vsend.get("format"), dict) else {}
            self.video_send_active = bool(vsend.get("active", self.camera_enabled))

        for rtrack in ready.get("receiveTracks") or ():
            if isinstance(rtrack, dict) and rtrack.get("media") == "video":
                self._register_video_rx_track(rtrack)

        if self.closed:
            return

        if self.is_video:
            if not self.is_conference:
                self._video_decoder = FFmpegVideoDecoder(
                    out_width=self.tg_video_width,
                    out_height=self.tg_video_height,
                    on_frame=self._on_decoded_rx_video,
                    on_keyframe_needed=self._on_rx_keyframe_needed,
                    max_pending=3,
                )
            vfmt = self.video_send_format or {}
            vcodec = str(vfmt.get("codec") or self.preferred_video_codec)
            if self.is_conference or vcodec != "h264":
                def_w, def_h, def_fps = (_CONF_VIDEO_MAX_WIDTH, _CONF_VIDEO_MAX_HEIGHT, _CONF_VIDEO_MAX_FPS)
                enc_w, enc_h = _clamp_oriented_dims(
                    int(vfmt.get("maxWidth") or def_w),
                    int(vfmt.get("maxHeight") or def_h),
                    _CONF_VIDEO_MAX_WIDTH,
                    _CONF_VIDEO_MAX_HEIGHT,
                )
                enc_fps = min(_CONF_VIDEO_MAX_FPS, max(5, int(vfmt.get("maxFps") or def_fps)))
            else:
                enc_w = int(vfmt.get("maxWidth") or max(self.tg_video_width, self.tg_video_height))
                enc_h = int(vfmt.get("maxHeight") or min(self.tg_video_width, self.tg_video_height))
                enc_fps = int(vfmt.get("maxFps") or self.tg_video_fps)
            self._video_encoder = FFmpegVideoEncoder(
                codec=vcodec,
                max_width=enc_w,
                max_height=enc_h,
                max_fps=enc_fps,
                bitrate_kbps=int(vfmt["bitrateKbps"]) if vfmt.get("bitrateKbps") else None,
                on_packet=self._on_encoded_tx_video,
            )

        self._tx_audio_task = asyncio.create_task(self._tx_audio_loop())
        if self._mixer is not None:
            self._mixer_task = asyncio.create_task(self._mixer_pump_loop())

        await self._start_send()
        if self.is_video:
            if self.video_send_active and self.camera_enabled:
                await self._start_video_send()
            await self._bridge_sock_command({"type": "call.watch", "callId": self.call_id, "enabled": True})
            if self.is_conference:
                await self._sync_conf_video_tracks()
            for tid, meta in list(self.video_rx_tracks.items()):
                if (
                    meta.get("active", True)
                    and meta.get("codec") in ("h264", "h265")
                    and tid not in self._conf_unwatched_tracks
                    and (not self.is_conference or self._is_conf_track_camera_enabled(tid))
                ):
                    self._schedule_initial_keyframe(tid)

        async for ev in sock.events():
            etype = ev.get("type")
            if etype == "audio.chunk":
                await self._on_wx_audio_chunk(ev)
            elif etype == "video.frame":
                await self._on_wx_video_frame(ev)
            elif etype in ("track.added", "track.updated"):
                await self.on_track_event(ev)
            elif etype == "track.removed":
                await self._on_track_removed(ev.get("trackId"))
            elif etype == "video.keyframe_requested":
                if self._video_encoder is not None:
                    self._video_encoder.force_keyframe()
            elif etype in ("call.error", "protocol.error"):
                log.warning("VoIP call %s media error from agent-wechat: %s", self.call_id, ev.get("code") or etype)

    async def _cleanup_media_plane(self) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            self._tx_audio_queue.put_nowait(None)
        current = asyncio.current_task()
        for kf_t in list(self._initial_kf_tasks.values()):
            if not kf_t.done():
                kf_t.cancel()
        self._initial_kf_tasks.clear()

        media_tasks = [
            self._mixer_task,
            self._tx_audio_task,
            self._rx_video_sync_task,
            self._conf_grid_flush_task,
        ]
        self._mixer_task = None
        self._tx_audio_task = None
        self._rx_video_sync_task = None
        self._conf_grid_flush_task = None
        self._rx_video_sync_queue.clear()
        for t in media_tasks:
            if t is not None and not t.done() and t is not current:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t

        if self._video_decoder is not None:
            await self._video_decoder.close()
            self._video_decoder = None
        for dec in list(self._conf_video_decoders.values()):
            await dec.close()
        self._conf_video_decoders.clear()
        self._conf_tiles.clear()
        self._conf_unwatched_tracks.clear()
        if self._video_encoder is not None:
            await self._video_encoder.close()
            self._video_encoder = None
        if self._mixer is not None:
            self._mixer.clear()
        if self.media is not None:
            with contextlib.suppress(Exception):
                await self.media.close()
            self.media = None

    async def _run_connected_media_guarded(self, mloop: asyncio.AbstractEventLoop) -> None:
        self._media_main_task = asyncio.current_task()
        self._tx_audio_queue = asyncio.Queue(maxsize=128)
        self._rx_video_sync_wakeup = asyncio.Event()
        self.media_loop = mloop
        try:
            if not self.closed and not self.entry.get("terminal"):
                await self._run_connected_media()
        except asyncio.CancelledError:
            pass
        finally:
            self.media_loop = None
            await self._cleanup_media_plane()
            self._media_main_task = None

    def _abort_on_media_loop(self) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            self._tx_audio_queue.put_nowait(None)
        if self._media_main_task is not None and not self._media_main_task.done():
            self._media_main_task.cancel()

    @staticmethod
    def _resolve_media_thread_done(fut: asyncio.Future[None], err: BaseException | None) -> None:
        if fut.done():
            return
        if err is not None:
            fut.set_exception(err)
        else:
            fut.set_result(None)

    async def run(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            self.bridge_loop = loop
            outgoing = self.entry.get("direction") == "outgoing"
            deadline = loop.time() + (OUTGOING_CONNECT_TIMEOUT_SECONDS if outgoing else CONNECT_TIMEOUT_SECONDS)
            ringback = RingbackToneGenerator(sample_rate=self.rate, frame_samples=self.ntg_frame) if outgoing else None
            frame_sec = self.ntg_frame / max(1, self.rate)
            next_tick = loop.time()

            while self.entry["stage"] != "connected":
                if self.entry["terminal"] or self.closed:
                    return
                now = loop.time()
                remaining = deadline - now
                if remaining <= 0:
                    if outgoing:
                        await self.bridge.voip_hangup(
                            self.entry, quiet=True, status="⚪ 对方长时间未接听，已取消呼叫"
                        )
                    else:
                        await self.bridge.voip_hangup(self.entry, quiet=True)
                    return
                if ringback is not None:
                    if now - next_tick > 0.08:
                        next_tick = now
                    while (
                        now >= next_tick
                        and self.entry["stage"] != "connected"
                        and not self.entry["terminal"]
                        and not self.closed
                    ):
                        rb_pcm = ringback.next_frame()
                        ts_ms = self._next_audio_capture_ts_ms()
                        with contextlib.suppress(Exception):
                            await self.ntg.send_external_frame(
                                self.user_id,
                                self.ntg_mod.StreamDevice.MICROPHONE,
                                rb_pcm,
                                make_ntg_frame_data(self.ntg_mod, ts_ms),
                            )
                        next_tick += frame_sec
                        now = loop.time()
                    wait_s = min(remaining, max(0.002, next_tick - now))
                else:
                    wait_s = remaining
                self.changed.clear()
                if self.entry["stage"] == "connected" or self.entry["terminal"] or self.closed:
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), timeout=wait_s)

            if self.entry["terminal"] or self.closed:
                return

            if self._uses_real_wechat_call_media(getattr(self.bridge, "wx", None)):
                done_fut: asyncio.Future[None] = loop.create_future()
                self._media_thread_done = done_fut

                def _thread_entry() -> None:
                    mloop = asyncio.new_event_loop()
                    asyncio.set_event_loop(mloop)
                    media_err: BaseException | None = None
                    try:
                        mloop.run_until_complete(self._run_connected_media_guarded(mloop))
                    except BaseException as exc:  # noqa: BLE001
                        if not isinstance(exc, asyncio.CancelledError):
                            media_err = exc
                    finally:
                        self.media_loop = None
                        with contextlib.suppress(Exception):
                            mloop.run_until_complete(mloop.shutdown_asyncgens())
                        mloop.close()
                        if not loop.is_closed():
                            with contextlib.suppress(RuntimeError):
                                loop.call_soon_threadsafe(self._resolve_media_thread_done, done_fut, media_err)

                mthread = threading.Thread(
                    target=_thread_entry,
                    name=f"voip-media-{str(self.call_id)[:16]}",
                    daemon=True,
                )
                self._media_thread = mthread
                mthread.start()
                await asyncio.shield(done_fut)
            else:
                self.media_loop = loop
                try:
                    await self._run_connected_media()
                finally:
                    self.media_loop = None
                    await self._cleanup_media_plane()

            if not self.closed and not self.entry["terminal"] and MEDIA_CLOSE_GRACE_SECONDS > 0:
                grace_deadline = loop.time() + MEDIA_CLOSE_GRACE_SECONDS
                while not self.closed and not self.entry["terminal"]:
                    rem = grace_deadline - loop.time()
                    if rem <= 0:
                        break
                    self.changed.clear()
                    try:
                        await asyncio.wait_for(self.changed.wait(), timeout=rem)
                    except asyncio.TimeoutError:
                        break
            if not self.closed and not self.entry["terminal"]:
                await self.bridge.voip_hangup(self.entry, quiet=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("VoIP call %s media session failed: %s", self.call_id, e)
            if not self.entry["terminal"]:
                await self.bridge.voip_hangup(self.entry, quiet=True)
        finally:
            await self.close()

    def _register_video_rx_track(self, track: dict) -> None:
        tid = track.get("id")
        if not isinstance(tid, int) or tid <= 0:
            return
        fmt = track.get("format") if isinstance(track.get("format"), dict) else {}
        prev = self.video_rx_tracks.get(tid) or {}
        pid = track.get("participantId")
        self.video_rx_tracks[tid] = {
            "id": tid,
            "codec": fmt.get("codec") or prev.get("codec") or "jpeg",
            "maxWidth": int(fmt.get("maxWidth") or prev.get("maxWidth") or 640),
            "maxHeight": int(fmt.get("maxHeight") or prev.get("maxHeight") or 480),
            "participantId": str(pid) if pid else str(prev.get("participantId") or ""),
            "active": bool(track.get("active", True)),
        }

    def _is_conf_track_camera_enabled(self, track_id: int) -> bool:
        meta = self.video_rx_tracks.get(track_id)
        if not isinstance(meta, dict) or not meta.get("active", True):
            return False
        pid = str(meta.get("participantId") or "").strip()
        if not pid:
            return True
        pcams = self.entry.get("participant_cameras")
        for p in self.entry.get("participants") or ():
            if isinstance(p, dict) and pid in (p.get("participantId"), p.get("contactId")):
                if p.get("membership") == "left":
                    return False
                if "cameraEnabled" in p:
                    return p["cameraEnabled"] is not False
                cid = str(p.get("contactId") or "").strip()
                if isinstance(pcams, dict) and cid and cid in pcams:
                    return pcams[cid] is not False
                break
        if isinstance(pcams, dict) and pid in pcams:
            return pcams[pid] is not False
        return True

    async def _sync_conf_video_tracks(self) -> None:
        """Cap watched conference video tracks at `VOIP_CONF_MAX_VIDEO_TILES` and prune disabled tiles/decoders."""
        if not self.is_conference or not self.is_video or self.closed or self.entry.get("terminal"):
            return
        eligible = [tid for tid in self.video_rx_tracks if self._is_conf_track_camera_enabled(tid)]
        wanted_watched = set(eligible[:VOIP_CONF_MAX_VIDEO_TILES])
        wanted_unwatched = set(eligible[VOIP_CONF_MAX_VIDEO_TILES:])

        for tid in sorted(self._conf_unwatched_tracks - wanted_unwatched):
            self._conf_unwatched_tracks.discard(tid)
            if tid in self.video_rx_tracks and self.media is not None:
                await self._bridge_sock_command(
                    {"type": "call.watch", "callId": self.call_id, "trackId": tid, "enabled": True}
                )
                if tid in wanted_watched and self.video_rx_tracks[tid].get("codec") in ("h264", "h265"):
                    self._schedule_initial_keyframe(tid)

        for tid in sorted(wanted_unwatched - self._conf_unwatched_tracks):
            self._conf_unwatched_tracks.add(tid)
            self._rx_seen_kf.discard(tid)
            if kf_t := self._initial_kf_tasks.pop(tid, None):
                kf_t.cancel()
            if self.media is not None:
                await self._bridge_sock_command(
                    {"type": "call.watch", "callId": self.call_id, "trackId": tid, "enabled": False}
                )

        tiles_removed = False
        for tid in list(self._conf_tiles):
            if tid not in wanted_watched:
                self._conf_tiles.pop(tid, None)
                tiles_removed = True
        for tid in list(self._conf_video_decoders):
            if tid not in wanted_watched:
                dec = self._conf_video_decoders.pop(tid, None)
                self._rx_seen_kf.discard(tid)
                if dec is not None:
                    await dec.close()

        if tiles_removed:
            if self._conf_tiles:
                await self._emit_conf_composite_now()
            else:
                if self._conf_grid_flush_task is not None and not self._conf_grid_flush_task.done():
                    self._conf_grid_flush_task.cancel()
                self._conf_grid_flush_task = None
                await self.sync_remote_camera_capture(False)

    def _ensure_av_tx_origin(self) -> float:
        if self._av_tx_origin is None:
            now = time.monotonic()
            self._av_tx_origin = now
            self._vtx_started_at = now
        return self._av_tx_origin

    async def _start_send(self) -> None:
        if self.media is not None and self.send_track is not None and self.send_gen is not None:
            origin = self._ensure_av_tx_origin()
            self._tx_seq = 0
            self._tx_samples = 0
            self._tx_clock_us = max(0, round((time.monotonic() - origin) * 1_000_000))
            self._tx_last_ts = -1
            self._tx_last_sample = 0
            self._tx_had_drop = False
            self._tx_trimmer.reset()
            await self.media.send_json(
                {"type": "track.start", "trackId": self.send_track, "generation": self.send_gen}
            )

    async def _start_video_send(self) -> None:
        if self.media is None or self.video_send_track is None or self.video_send_gen is None:
            return
        key = (self.video_send_track, self.video_send_gen)
        if self._video_started_key == key:
            return
        self._ensure_av_tx_origin()
        self._vtx_seq = 0
        self._tx_need_kf = False
        self._video_started_key = key
        await self.media.send_json(
            {"type": "track.start", "trackId": self.video_send_track, "generation": self.video_send_gen}
        )

    def _schedule_initial_keyframe(self, track_id: int) -> None:
        if self.closed or track_id <= 0 or track_id in self._rx_seen_kf or track_id in self._initial_kf_tasks:
            return

        async def _wait_req() -> None:
            try:
                await asyncio.sleep(INITIAL_KEYFRAME_WAIT_SECONDS)
                if (
                    not self.closed
                    and not self.entry["terminal"]
                    and track_id not in self._rx_seen_kf
                    and self.video_rx_tracks.get(track_id, {}).get("active", True)
                ):
                    await self._request_keyframe(track_id)
            finally:
                self._initial_kf_tasks.pop(track_id, None)

        self._initial_kf_tasks[track_id] = asyncio.create_task(_wait_req())

    async def _request_keyframe(self, track_id: int) -> None:
        if self.media is None or track_id <= 0:
            return
        now = time.monotonic()
        if now - self._rx_last_kf_req.get(track_id, 0.0) < KEYFRAME_REQ_COOLDOWN:
            return
        self._rx_last_kf_req[track_id] = now
        with contextlib.suppress(OSError, WeChatError):
            await self.media.send_json({"type": "video.request_keyframe", "trackId": int(track_id)})

    async def _on_rx_keyframe_needed(self) -> None:
        for tid, meta in list(self.video_rx_tracks.items()):
            if meta.get("active", True):
                await self._request_keyframe(tid)

    async def _on_wx_audio_chunk(self, ev: dict) -> None:
        raw_pcm = ev.get("pcm")
        if not isinstance(raw_pcm, (bytes, bytearray)) or not raw_pcm:
            return
        if self._mixer is not None and self._mixer_task is not None:
            pre_buf_ms = self._mixer.max_buffered_ms()
            raw_seq = ev.get("sequence")
            seq = int(raw_seq) if isinstance(raw_seq, int) else None
            self._mixer.push_track(int(ev.get("trackId") or 0), bytes(raw_pcm), sequence=seq)
            wx_ts_us = int(ev.get("timestampMicros") or 0)
            if wx_ts_us > 0 or self._rx_audio_wx_ref is not None:
                chunk_ms = ((len(raw_pcm) & ~1) // 2) * 1000.0 / max(1, self.rate)
                if wx_ts_us > 0:
                    end_wx_ms = wx_ts_us / 1000.0 + chunk_ms
                    playout_wall = time.monotonic() + (pre_buf_ms + chunk_ms + VOIP_NTG_AUDIO_PIPELINE_LEAD_MS) / 1000.0
                    self._rx_audio_wx_ref = (end_wx_ms, playout_wall)
            return
        for chunk in self._rx_slicer.push(raw_pcm):
            ts_ms = self._next_audio_capture_ts_ms()
            with contextlib.suppress(Exception):
                await self.ntg.send_external_frame(
                    self.user_id,
                    self.ntg_mod.StreamDevice.MICROPHONE,
                    chunk,
                    make_ntg_frame_data(self.ntg_mod, ts_ms),
                )

    async def _mixer_pump_loop(self) -> None:
        assert self._mixer is not None
        loop = asyncio.get_running_loop()
        frame_sec = self.ntg_frame / max(1, self.rate)
        next_tick = loop.time()
        try:
            while not self.closed and not self.entry["terminal"]:
                now = loop.time()
                if now < next_tick:
                    await asyncio.sleep(next_tick - now)
                    continue
                if self.closed or self.entry["terminal"]:
                    break
                if now - next_tick > 0.18:
                    next_tick = now
                while now >= next_tick and not self.closed and not self.entry["terminal"]:
                    mixed = self._mixer.mix_frame()
                    ts_ms = self._next_audio_capture_ts_ms()
                    with contextlib.suppress(Exception):
                        await self.ntg.send_external_frame(
                            self.user_id,
                            self.ntg_mod.StreamDevice.MICROPHONE,
                            mixed,
                            make_ntg_frame_data(self.ntg_mod, ts_ms),
                        )
                    next_tick += frame_sec
                    now = loop.time()
        except asyncio.CancelledError:
            raise

    async def _tx_audio_loop(self) -> None:
        try:
            while not self.closed:
                raw = await self._tx_audio_queue.get()
                if raw is None or self.closed:
                    break
                if (
                    self.muted
                    or self.entry["terminal"]
                    or self.media is None
                    or self.send_track is None
                    or self.send_gen is None
                ):
                    continue
                for chunk in self._tx_slicer.push(raw):
                    n_samples = len(chunk) // 2
                    peak = pcm_peak(chunk)
                    if self._tx_trimmer.should_drop(n_samples, peak):
                        self._tx_had_drop = True
                        continue
                    if self._tx_had_drop:
                        chunk = _crossfade_pcm16_head(chunk, self._tx_last_sample)
                        self._tx_had_drop = False
                    self._tx_last_sample = _last_pcm16_sample(chunk, self._tx_last_sample)
                    self._tx_seq += 1
                    chunk_us = n_samples * 1_000_000 // max(1, self.rate)
                    wall_us = max(0, round((time.monotonic() - self._ensure_av_tx_origin()) * 1_000_000))
                    if wall_us - self._tx_clock_us > 80_000:
                        self._tx_clock_us = max(self._tx_clock_us, wall_us - chunk_us)
                    elif self._tx_clock_us - wall_us > 250_000:
                        self._tx_clock_us = max(self._tx_last_ts + 1, wall_us)
                    ts = self._tx_clock_us
                    if ts <= self._tx_last_ts:
                        ts = self._tx_last_ts + 1
                    self._tx_last_ts = ts
                    self._tx_clock_us = ts + chunk_us
                    self._tx_samples += n_samples
                    frame = encode_wxcm_frame(
                        self.send_track,
                        self.send_gen,
                        chunk,
                        kind=WXCM_KIND_PCM_S16LE,
                        sequence=self._tx_seq,
                        timestamp_micros=ts,
                    )
                    with contextlib.suppress(OSError, WeChatError):
                        await self.media.send_bytes(frame)
        except asyncio.CancelledError:
            raise

    def _is_rx_video_blocked(self) -> bool:
        if self.is_conference:
            return not self._conf_tiles
        return self.entry.get("remote_camera") is False

    async def _on_wx_video_frame(self, ev: dict) -> None:
        if not self.is_video:
            return
        payload = ev.get("payload")
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            return
        tid = int(ev.get("trackId") or 0)
        kind = int(ev.get("kind") or WXCM_KIND_JPEG)
        flags = int(ev.get("flags") or 0)

        if self.is_conference:
            if tid <= 0:
                tid = next(iter(self.video_rx_tracks), 1)
            if tid not in self.video_rx_tracks:
                self._register_video_rx_track({"id": tid, "active": True})
                await self._sync_conf_video_tracks()
            if tid in self._conf_unwatched_tracks or not self._is_conf_track_camera_enabled(tid):
                return
            if flags & 0x01 and tid > 0:
                self._rx_seen_kf.add(tid)
                if kf_t := self._initial_kf_tasks.pop(tid, None):
                    kf_t.cancel()
            dec = self._conf_video_decoders.get(tid)
            if dec is None:
                if len(self._conf_video_decoders) >= VOIP_CONF_MAX_VIDEO_TILES:
                    await self._sync_conf_video_tracks()
                    if tid in self._conf_unwatched_tracks:
                        return
                dec = FFmpegVideoDecoder(
                    out_width=_CONF_VIDEO_MAX_WIDTH,
                    out_height=_CONF_VIDEO_MAX_HEIGHT,
                    on_frame=lambda raw, w, h, rot, t=tid: self._on_conf_track_decoded(t, raw, w, h, rot),
                    on_keyframe_needed=lambda t=tid: self._request_keyframe(t),
                    max_pending=3,
                )
                self._conf_video_decoders[tid] = dec
            await dec.push_packet(
                kind,
                flags,
                bytes(payload),
                discontinuity=bool(ev.get("discontinuity")),
                timestamp_micros=int(ev.get("timestampMicros") or 0),
            )
            return

        if self._video_decoder is None or self.entry.get("remote_camera") is False:
            return
        if flags & 0x01 and tid > 0:
            self._rx_seen_kf.add(tid)
            if kf_t := self._initial_kf_tasks.pop(tid, None):
                kf_t.cancel()
        await self._video_decoder.push_packet(
            kind,
            flags,
            bytes(payload),
            discontinuity=bool(ev.get("discontinuity")),
            timestamp_micros=int(ev.get("timestampMicros") or 0),
        )

    async def _on_conf_track_decoded(
        self, track_id: int, i420: bytes, width: int, height: int, rotation_deg: int
    ) -> None:
        if (
            self.closed
            or self.entry["terminal"]
            or track_id in self._conf_unwatched_tracks
            or not self._is_conf_track_camera_enabled(track_id)
        ):
            return
        dec = self._conf_video_decoders.get(track_id)
        wx_ts_us, arr_at = dec.last_frame_timing if dec is not None else (0, time.monotonic())
        prev = self._conf_tiles.get(track_id)
        self._conf_tiles[track_id] = {
            "i420": i420,
            "w": int(width),
            "h": int(height),
            "rot": int(rotation_deg),
            "ts_us": wx_ts_us,
            "arr_at": arr_at,
            "cache": prev["cache"] if isinstance(prev, dict) and "cache" in prev else {},
        }
        self._conf_video_ever_received = True
        if not self._remote_capture_cam_on:
            await self.sync_remote_camera_capture(True)

        if len(self._conf_tiles) == 1:
            if self._conf_grid_flush_task is not None and not self._conf_grid_flush_task.done():
                self._conf_grid_flush_task.cancel()
            self._conf_grid_flush_task = None
            await self._on_decoded_rx_video(i420, width, height, rotation_deg, timing=(wx_ts_us, arr_at))
            return

        min_interval = 1.0 / min(_CONF_VIDEO_MAX_FPS, max(5, self.tg_video_fps))
        now = time.monotonic()
        elapsed = now - self._conf_grid_last_emit_at
        if elapsed >= min_interval:
            if self._conf_grid_flush_task is not None and not self._conf_grid_flush_task.done():
                self._conf_grid_flush_task.cancel()
            self._conf_grid_flush_task = None
            await self._emit_conf_composite_now()
        elif self._conf_grid_flush_task is None or self._conf_grid_flush_task.done():
            wait_s = max(0.004, min_interval - elapsed)
            self._conf_grid_flush_task = asyncio.create_task(self._delayed_conf_grid_flush(wait_s))

    async def _delayed_conf_grid_flush(self, delay_s: float) -> None:
        try:
            await asyncio.sleep(delay_s)
            if not self.closed and not self.entry["terminal"] and self._conf_tiles:
                await self._emit_conf_composite_now()
        except asyncio.CancelledError:
            raise
        finally:
            if self._conf_grid_flush_task is asyncio.current_task():
                self._conf_grid_flush_task = None

    async def _emit_conf_composite_now(self) -> None:
        if self.closed or self.entry["terminal"] or not self._conf_tiles:
            return
        ordered_tids = [tid for tid in self.video_rx_tracks if tid in self._conf_tiles]
        for tid in self._conf_tiles:
            if tid not in ordered_tids:
                ordered_tids.append(tid)
        selected = [self._conf_tiles[tid] for tid in ordered_tids[:VOIP_CONF_MAX_VIDEO_TILES]]
        if not selected:
            return
        self._conf_grid_last_emit_at = time.monotonic()
        if len(selected) == 1:
            t0 = selected[0]
            await self._on_decoded_rx_video(
                t0["i420"], t0["w"], t0["h"], t0["rot"], timing=(t0["ts_us"], t0["arr_at"])
            )
            return
        tile_inputs = [(t["i420"], t["w"], t["h"], t["rot"]) for t in selected]
        tile_caches = [t["cache"] for t in selected]
        latest_arr = max(t["arr_at"] for t in selected)
        latest_ts = max(t["ts_us"] for t in selected)
        comp_raw, comp_w, comp_h, comp_rot = await asyncio.to_thread(
            composite_i420_grid,
            tile_inputs,
            max_width=self.tg_video_width,
            max_height=self.tg_video_height,
            caches=tile_caches,
        )
        if not self.closed and not self.entry["terminal"] and self._conf_tiles:
            await self._on_decoded_rx_video(
                comp_raw, comp_w, comp_h, comp_rot, timing=(latest_ts, latest_arr)
            )

    def _compute_rx_video_sync_delay_s(
        self, now: float, *, timing: tuple[int, float] | None = None
    ) -> float:
        if self._mixer is None or self._mixer_task is None:
            return 0.0
        if timing is not None:
            v_wx_us, v_arr_at = timing
        else:
            v_wx_us, v_arr_at = self._video_decoder.last_frame_timing if self._video_decoder is not None else (0, 0.0)
        if v_wx_us > 0 and self._rx_audio_wx_ref is not None:
            a_end_wx_ms, a_playout_wall = self._rx_audio_wx_ref
            cur_a_wx_ms = a_end_wx_ms - (a_playout_wall - now) * 1000.0
            lead_ms = (v_wx_us / 1000.0) - cur_a_wx_ms
            if -500.0 <= lead_ms <= 500.0:
                return min(VOIP_MAX_AV_SYNC_DELAY_SECONDS, max(0.0, lead_ms / 1000.0))
        buf_ms = self._mixer.max_buffered_ms()
        if buf_ms <= 0.0:
            return 0.0
        dec_elapsed_s = max(0.0, now - v_arr_at) if v_arr_at > 0.0 else 0.0
        target_s = (buf_ms + VOIP_NTG_AUDIO_PIPELINE_LEAD_MS) / 1000.0 - dec_elapsed_s
        return min(VOIP_MAX_AV_SYNC_DELAY_SECONDS, max(0.0, target_s))

    async def _send_rx_video_to_ntg(self, i420: bytes, width: int, height: int, rotation_deg: int) -> None:
        if self.closed or self.entry["terminal"] or self._is_rx_video_blocked():
            return
        ts_ms = int(time.monotonic() * 1000)
        with contextlib.suppress(Exception):
            await self.ntg.send_external_frame(
                self.user_id,
                self.ntg_mod.StreamDevice.CAMERA,
                i420,
                make_ntg_frame_data(self.ntg_mod, ts_ms, int(rotation_deg), int(width), int(height)),
            )

    async def _rx_video_sync_loop(self) -> None:
        try:
            while not self.closed and not self.entry["terminal"]:
                if not self._rx_video_sync_queue:
                    self._rx_video_sync_wakeup.clear()
                    if not self._rx_video_sync_queue:
                        await self._rx_video_sync_wakeup.wait()
                    continue
                if self._is_rx_video_blocked():
                    self._rx_video_sync_queue.clear()
                    continue
                due_at, i420, w, h, rot = self._rx_video_sync_queue[0]
                wait_s = due_at - time.monotonic()
                if wait_s > 0.002:
                    await asyncio.sleep(min(wait_s, VOIP_MAX_AV_SYNC_DELAY_SECONDS))
                    continue
                if not self._rx_video_sync_queue:
                    continue
                _, i420, w, h, rot = self._rx_video_sync_queue.popleft()
                await self._send_rx_video_to_ntg(i420, w, h, rot)
        except asyncio.CancelledError:
            raise

    async def _on_decoded_rx_video(
        self,
        i420: bytes,
        width: int,
        height: int,
        rotation_deg: int,
        *,
        timing: tuple[int, float] | None = None,
    ) -> None:
        if self.closed or self.entry["terminal"] or self._is_rx_video_blocked():
            return
        now = time.monotonic()
        delay_s = self._compute_rx_video_sync_delay_s(now, timing=timing)
        if delay_s <= 0.002 and not self._rx_video_sync_queue:
            await self._send_rx_video_to_ntg(i420, width, height, rotation_deg)
            return
        self._rx_video_sync_queue.append((now + delay_s, i420, int(width), int(height), int(rotation_deg)))
        if self._rx_video_sync_task is None or self._rx_video_sync_task.done():
            self._rx_video_sync_task = asyncio.create_task(self._rx_video_sync_loop())
        self._rx_video_sync_wakeup.set()

    async def _on_encoded_tx_video(self, kind: int, flags: int, payload: bytes) -> None:
        if (
            self.closed
            or self.entry["terminal"]
            or not self.camera_enabled
            or not self.video_send_active
            or self.media is None
            or self.video_send_track is None
            or self.video_send_gen is None
        ):
            return
        inter_coded = kind in (WXCM_KIND_H264, WXCM_KIND_H265)
        is_kf = bool(flags & 0x01)
        buf_limit = VIDEO_WS_MAX_BUFFER * 8 if self.preferred_video_codec == "h264" else VIDEO_WS_MAX_BUFFER * 2
        if getattr(self.media, "write_buffer_size", lambda: 0)() > buf_limit:
            if inter_coded:
                self._tx_need_kf = True
                if self._video_encoder is not None:
                    self._video_encoder.force_keyframe()
            await self._maybe_clear_tx_video()
            return
        if inter_coded and self._tx_need_kf:
            if not is_kf:
                if self._video_encoder is not None:
                    self._video_encoder.force_keyframe()
                return
            self._tx_need_kf = False
        self._vtx_seq += 1
        if self._video_encoder is not None and self._video_encoder.last_packet_capture_at > 0.0:
            cap_at = self._video_encoder.last_packet_capture_at
            self._video_encoder.last_packet_capture_at = 0.0
        else:
            cap_at = time.monotonic()
        ts_us = max(0, round((cap_at - self._ensure_av_tx_origin()) * 1_000_000))
        if ts_us <= self._vtx_last_ts:
            ts_us = self._vtx_last_ts + 1
        self._vtx_last_ts = ts_us
        with contextlib.suppress(OSError, WeChatError, ValueError):
            frame = encode_wxcm_frame(
                self.video_send_track,
                self.video_send_gen,
                payload,
                kind=kind,
                flags=flags,
                sequence=self._vtx_seq,
                timestamp_micros=ts_us,
            )
            await self.media.send_bytes(frame)

    async def _maybe_clear_tx_video(self) -> None:
        now = time.monotonic()
        if now - self._tx_last_kf_req < KEYFRAME_REQ_COOLDOWN:
            return
        self._tx_last_kf_req = now
        await self._bridge_sock_command({"type": "call.clear_video", "callId": self.call_id}, min_proto=4)

    async def _on_track_removed(self, track_id: Any) -> None:
        if isinstance(track_id, int):
            if self._mixer is not None:
                self._mixer.remove_track(track_id)
            if track_id in self.video_rx_tracks:
                self.video_rx_tracks.pop(track_id, None)
                self._conf_unwatched_tracks.discard(track_id)
                self._rx_seen_kf.discard(track_id)
                self._rx_last_kf_req.pop(track_id, None)
                if kf_t := self._initial_kf_tasks.pop(track_id, None):
                    kf_t.cancel()
            if self.is_conference:
                await self._sync_conf_video_tracks()

    async def on_track_event(self, event: dict) -> None:
        mloop = self.media_loop
        if mloop is not None and mloop is not asyncio.get_running_loop():
            if not mloop.is_closed():
                fut = asyncio.run_coroutine_threadsafe(self.on_track_event(event), mloop)
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(fut)
            return
        if event.get("type") == "track.removed":
            await self._on_track_removed(event.get("trackId"))
            return
        track = event.get("track")
        if not isinstance(track, dict):
            return
        media = track.get("media")
        direction = track.get("direction")
        if media == "audio" and direction == "send" and track.get("id") == self.send_track:
            self.send_gen = track.get("generation")
            with contextlib.suppress(OSError, WeChatError):
                await self._start_send()
        elif media == "video" and self.is_video:
            if direction == "send":
                self.video_send_track = track.get("id")
                self.video_send_gen = track.get("generation")
                if isinstance(track.get("format"), dict):
                    self.video_send_format = track["format"]
                    if self._video_encoder is not None:
                        vfmt = self.video_send_format
                        upd_w = vfmt.get("maxWidth")
                        upd_h = vfmt.get("maxHeight")
                        upd_fps = vfmt.get("maxFps")
                        if self.is_conference:
                            upd_w, upd_h = _clamp_oriented_dims(
                                int(upd_w or _CONF_VIDEO_MAX_WIDTH),
                                int(upd_h or _CONF_VIDEO_MAX_HEIGHT),
                                _CONF_VIDEO_MAX_WIDTH,
                                _CONF_VIDEO_MAX_HEIGHT,
                            )
                            upd_fps = min(_CONF_VIDEO_MAX_FPS, max(5, int(upd_fps or _CONF_VIDEO_MAX_FPS)))
                        self._video_encoder.update_limits(
                            codec=vfmt.get("codec"),
                            max_width=upd_w,
                            max_height=upd_h,
                            max_fps=upd_fps,
                            bitrate_kbps=vfmt.get("bitrateKbps"),
                        )
                self.video_send_active = bool(track.get("active", self.camera_enabled))
                if self.video_send_active and self.camera_enabled:
                    with contextlib.suppress(OSError, WeChatError):
                        await self._start_video_send()
            elif direction == "receive":
                tid = track.get("id")
                self._register_video_rx_track(track)
                if self.is_conference:
                    await self._sync_conf_video_tracks()
                if not track.get("active", True) and isinstance(tid, int):
                    self._rx_seen_kf.discard(tid)
                    if kf_t := self._initial_kf_tasks.pop(tid, None):
                        kf_t.cancel()
                elif (
                    isinstance(tid, int)
                    and tid not in self._conf_unwatched_tracks
                    and (not self.is_conference or self._is_conf_track_camera_enabled(tid))
                    and self.video_rx_tracks.get(tid, {}).get("codec") in ("h264", "h265")
                ):
                    self._schedule_initial_keyframe(tid)

    def schedule_ending_close(self) -> None:
        if self.closed or (self.ending_task is not None and not self.ending_task.done()):
            return
        self.ending_task = asyncio.create_task(self._ending_close())

    async def _ending_close(self) -> None:
        await asyncio.sleep(ENDING_MEDIA_GRACE_SECONDS)
        if not self.closed:
            await self.close()

    async def close(self) -> None:
        was_closed = self.closed
        self.closed = True
        self.changed.set()

        cur_loop = asyncio.get_running_loop()
        mloop = self.media_loop
        if mloop is not None and mloop is not cur_loop and not mloop.is_closed():
            with contextlib.suppress(RuntimeError):
                mloop.call_soon_threadsafe(self._abort_on_media_loop)

        if self._media_thread_done is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._media_thread_done)
        elif not was_closed:
            await self._cleanup_media_plane()

        if was_closed:
            return

        current = asyncio.current_task()
        aux_tasks = [self.ending_task, self.task]
        self.ending_task = None
        for t in aux_tasks:
            if t is not None and not t.done() and t is not current:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t

        sessions = getattr(self.bridge, "_voip_sessions", None)
        if isinstance(sessions, dict) and sessions.get(self.call_id) is self:
            sessions.pop(self.call_id, None)
        if self.readied:
            await self.bridge._withdraw_call_readiness()
        active_ctx = getattr(self.bridge, "_active_voip_call", None)
        if isinstance(active_ctx, dict) and active_ctx.get("wx_call_id") == self.call_id:
            await self.bridge._teardown_active_voip_call(discard_tg=True, reason="hangup")
        await self.bridge._sync_call_msg(self.entry)
