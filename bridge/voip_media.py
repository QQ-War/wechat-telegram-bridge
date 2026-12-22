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
import time
from typing import Awaitable, Callable

from .stickers import find_ffmpeg
from .wechat import (
    WXCM_KIND_H264,
    WXCM_KIND_H265,
    WXCM_KIND_JPEG,
    WXCM_MAX_VIDEO_PAYLOAD,
)

log = logging.getLogger("bridge.voip")

# Uplink queue watermarks matching bridge/webapp/calls.py so agent-wechat's 8s uplink buffer never overflows.
TX_BACKLOG_SOFT_MS = 120.0
TX_BACKLOG_HARD_MS = 300.0
TX_QUIET_PEAK = 400

_LIBX264_CACHE: dict[str, bool] = {}
_START_CODE_RE = re.compile(rb"\x00\x00\x00\x01|(?<!\x00)\x00\x00\x01")
_RAW_READ_CHUNK_BYTES = 2048


def _decode_jpeg_to_i420(payload: bytes, out_w: int, out_h: int) -> bytes | None:
    """Decode a single JPEG frame into a letterboxed (out_w x out_h) planar I420 buffer using Pillow."""
    from PIL import Image

    with Image.open(io.BytesIO(payload)) as im:
        src_w, src_h = im.size
        if src_w <= 0 or src_h <= 0:
            return None
        ycbcr = im.convert("YCbCr")
        scale = min(out_w / src_w, out_h / src_h)
        scaled_w = max(2, min(out_w, int(round(src_w * scale / 2.0)) * 2))
        scaled_h = max(2, min(out_h, int(round(src_h * scale / 2.0)) * 2))
        if (scaled_w, scaled_h) != (src_w, src_h):
            ycbcr = ycbcr.resize((scaled_w, scaled_h), Image.Resampling.BILINEAR)
        if (scaled_w, scaled_h) != (out_w, out_h):
            # Black in BT.601 YCbCr is (16, 128, 128)
            canvas = Image.new("YCbCr", (out_w, out_h), (16, 128, 128))
            canvas.paste(ycbcr, ((out_w - scaled_w) // 2, (out_h - scaled_h) // 2))
            ycbcr = canvas
        y_ch, cb_ch, cr_ch = ycbcr.split()
        half = (out_w // 2, out_h // 2)
        u_plane = cb_ch.resize(half, Image.Resampling.BILINEAR).tobytes()
        v_plane = cr_ch.resize(half, Image.Resampling.BILINEAR).tobytes()
        return y_ch.tobytes() + u_plane + v_plane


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
    """Slice arbitrary incoming PCM_S16LE byte chunks into exact fixed-duration frames (e.g. 640 B = 20 ms @ 16 kHz)."""

    def __init__(self, frame_bytes: int = 640) -> None:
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


class UplinkBacklogTrimmer:
    """Estimate queued samples in agent-wechat's wall-clock uplink and shed surplus chunks."""

    def __init__(
        self,
        sample_rate: int = 16000,
        *,
        soft_ms: float = TX_BACKLOG_SOFT_MS,
        hard_ms: float = TX_BACKLOG_HARD_MS,
        quiet_peak: int = TX_QUIET_PEAK,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.soft_ms = float(soft_ms)
        self.hard_ms = float(hard_ms)
        self.quiet_peak = int(quiet_peak)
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
            self._backlog = max(0.0, self._backlog - (ts - self._last_at) * rate)
        self._last_at = ts
        after_ms = (self._backlog + num_samples) * 1000.0 / rate
        if after_ms > self.hard_ms or (after_ms > self.soft_ms and peak < self.quiet_peak):
            self.trimmed_samples += num_samples
            return True
        self._backlog += num_samples
        return False


class _MixerTrack:
    __slots__ = ("samples", "active", "last_sample", "updated_at")

    def __init__(self, now: float) -> None:
        self.samples: deque[int] = deque()
        self.active: bool = False
        self.last_sample: int = 0
        self.updated_at: float = now


class ConferenceAudioMixer:
    """Per-track adaptive jitter buffer and soft-clipped multi-party PCM16 mixer for WeChat group voice calls."""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_samples: int = 320,
        *,
        start_buffer_ms: float = 80.0,
        max_backlog_ms: float = 400.0,
        idle_timeout_s: float = 30.0,
    ) -> None:
        self.sample_rate = max(1, int(sample_rate))
        self.frame_samples = max(1, int(frame_samples))
        self.start_samples = max(self.frame_samples, round(self.sample_rate * start_buffer_ms / 1000.0))
        self.max_samples = max(self.start_samples + self.frame_samples, round(self.sample_rate * max_backlog_ms / 1000.0))
        self.idle_timeout_s = float(idle_timeout_s)
        self._tracks: dict[int, _MixerTrack] = {}
        self._silence = b"\x00" * (self.frame_samples * 2)

    @property
    def track_count(self) -> int:
        return len(self._tracks)

    def remove_track(self, track_id: int) -> None:
        self._tracks.pop(int(track_id), None)

    def clear(self) -> None:
        self._tracks.clear()

    def push_track(self, track_id: int, pcm: bytes, *, now: float | None = None) -> None:
        usable = len(pcm) & ~1
        if usable <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        tid = int(track_id)
        tr = self._tracks.get(tid)
        if tr is None:
            tr = _MixerTrack(ts)
            self._tracks[tid] = tr
        else:
            tr.updated_at = ts

        arr = array.array("h")
        arr.frombytes(pcm[:usable])
        if sys.byteorder != "little":
            arr.byteswap()
        tr.samples.extend(arr)

        if len(tr.samples) > self.max_samples:
            drop = len(tr.samples) - self.start_samples
            prev = tr.last_sample
            for _ in range(drop):
                prev = tr.samples.popleft()
            # Short 8-sample linear crossfade to avoid a discontinuity click after overrun trim.
            fade_n = min(8, len(tr.samples))
            for i in range(fade_n):
                alpha = (i + 1) / (fade_n + 1)
                tr.samples[i] = round(prev * (1.0 - alpha) + tr.samples[i] * alpha)

    def mix_frame(self, *, now: float | None = None) -> bytes:
        if not self._tracks:
            return self._silence
        ts = time.monotonic() if now is None else float(now)
        n = self.frame_samples
        acc: list[int] | None = None

        for tid, tr in list(self._tracks.items()):
            if not tr.samples and (ts - tr.updated_at) > self.idle_timeout_s:
                self._tracks.pop(tid, None)
                continue
            if not tr.active:
                if len(tr.samples) < self.start_samples:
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
                tr.active = True

            if acc is None:
                acc = [0] * n
            q = tr.samples
            avail = len(q)
            take = n if avail >= n else avail
            last = tr.last_sample
            for i in range(take):
                last = q.popleft()
                acc[i] += last
            if take < n:
                tr.active = False
                cur = float(last)
                for i in range(take, n):
                    cur *= 0.85
                    if abs(cur) < 1.0:
                        cur = 0.0
                        break
                    acc[i] += round(cur)
                last = round(cur)
            tr.last_sample = last

        if acc is None:
            return self._silence

        out = array.array("h", (
            s if -16384 <= s <= 16384 else soft_clip_s16(float(s))
            for s in acc
        ))
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()


class RingbackToneGenerator:
    """Dual-sine (440 Hz + 480 Hz) North American / ITU soft ringback generator with click-free linear ramps."""

    def __init__(
        self,
        sample_rate: int = 16000,
        frame_samples: int = 320,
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
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


class FFmpegVideoDecoder:
    """Async low-latency FFmpeg pipe decoder: WXCM (H.264 / H.265 / JPEG) -> fixed-canvas I420 (YUV420p)."""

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
        self._accepted_kind: int | None = None
        self._queue: asyncio.Queue[tuple[int, int, bytes] | None] = asyncio.Queue()
        self._writer_task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._rot_queue: deque[int] = deque(maxlen=64)
        self._last_rot: int = 0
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

    async def push_packet(self, kind: int, flags: int, payload: bytes) -> None:
        if self._closed or not payload or len(payload) > WXCM_MAX_VIDEO_PAYLOAD:
            return
        inter_coded = kind in (WXCM_KIND_H264, WXCM_KIND_H265)
        is_kf = bool(flags & 0x01)
        if kind != self._accepted_kind:
            self._accepted_kind = kind
            if inter_coded:
                self._seen_kf = False
                self._need_kf = False

        if inter_coded:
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
        await self._queue.put((kind, flags, payload))

    async def _ensure_proc(self, kind: int) -> asyncio.subprocess.Process | None:
        if self._proc is not None and self._proc.returncode is None and self._cur_kind == kind:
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
        w, h = self.out_width, self.out_height
        vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-hide_banner", "-loglevel", "error",
            "-threads", "1",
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
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._proc = proc
        self._cur_kind = kind
        self._rot_queue.clear()
        self._reader_task = asyncio.create_task(self._reader_loop(proc, w, h))
        return proc

    async def _writer_loop(self) -> None:
        try:
            while not self._closed:
                item = await self._queue.get()
                if item is None:
                    break
                kind, flags, payload = item
                if kind == WXCM_KIND_JPEG:
                    try:
                        i420 = await asyncio.to_thread(_decode_jpeg_to_i420, payload, self.out_width, self.out_height)
                    except Exception:
                        i420 = None
                    if i420 is not None and not self._closed:
                        await self.on_frame(i420, self.out_width, self.out_height, 0)
                    continue
                proc = await self._ensure_proc(kind)
                if proc is None or proc.stdin is None:
                    continue
                rot = wxcm_flag_to_rotation(flags) if kind in (WXCM_KIND_H264, WXCM_KIND_H265) else 0
                self._rot_queue.append(rot)
                self._last_rot = rot
                # ITU-T H.264/H.265 Annex B.1.1 allows trailing_zero_8bits (0x00) at the end of a NAL unit;
                # padding small frames to 1024 B prevents libavformat's rawdec avio_read(1024) from waiting.
                pad = b"\x00" * max(0, _RAW_READ_CHUNK_BYTES - len(payload))
                try:
                    proc.stdin.write(payload + pad)
                    await proc.stdin.drain()
                except (ConnectionError, BrokenPipeError, OSError):
                    await self._stop_proc()
        except asyncio.CancelledError:
            raise

    async def _reader_loop(self, proc: asyncio.subprocess.Process, width: int, height: int) -> None:
        frame_bytes = width * height * 3 // 2
        assert proc.stdout is not None
        try:
            while not self._closed:
                raw = await proc.stdout.readexactly(frame_bytes)
                rot = self._rot_queue.popleft() if self._rot_queue else self._last_rot
                await self.on_frame(raw, width, height, rot)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise

    async def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        reader, self._reader_task = self._reader_task, None
        await _terminate_proc(proc)
        if reader is not None and not reader.done() and reader is not asyncio.current_task():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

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
    return max(600, min(2500, (long_e * short_e * 500) // (640 * 480)))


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
            self.max_width = min(640, max(64, int(max_width)))
            self.max_height = min(480, max(64, int(max_height)))
            self.max_fps = min(15, max(5, int(max_fps)))
        else:
            self.max_width = max(64, int(max_width))
            self.max_height = max(64, int(max_height))
            self.max_fps = min(24, max(5, int(max_fps)))
        self.bitrate_kbps = bitrate_kbps
        self.on_packet = on_packet

        self._proc: asyncio.subprocess.Process | None = None
        self._proc_sig: tuple[int, int, int] | None = None  # (src_w, src_h, rot_for_filter)
        self._cur_rot: int = 0
        self._force_kf = False
        self._latest: tuple[bytes, int, int, int] | None = None
        self._wakeup = asyncio.Event()
        self._writer_task: asyncio.Task | None = None
        self._reader_task: asyncio.Task | None = None
        self._closed = False

    def force_keyframe(self) -> None:
        """Force the next encoded H.264 output frame to be an SPS+PPS+IDR keyframe."""
        if self.codec == "h264":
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
        cap_w, cap_h, cap_fps = (640, 480, 15) if self.codec == "jpeg" else (1920, 1080, 24)
        if max_width is not None:
            nw = min(cap_w, max(64, int(max_width)))
            if nw != self.max_width:
                self.max_width = nw
                changed = True
        if max_height is not None:
            nh = min(cap_h, max(64, int(max_height)))
            if nh != self.max_height:
                self.max_height = nh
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
            self._force_kf = True

    async def push_i420(self, data: bytes, width: int, height: int, rotation_deg: int = 0) -> None:
        if self._closed or width <= 0 or height <= 0:
            return
        expected = width * height * 3 // 2
        if len(data) < expected:
            return
        if len(data) > expected:
            data = data[:expected]
        # Latest-frame slot: overwrite any unconsumed frame so slow encoding never accumulates multi-second lag.
        self._latest = (data, int(width), int(height), int(rotation_deg) % 360)
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop())
        self._wakeup.set()

    async def _ensure_proc(self, src_w: int, src_h: int, rotation_deg: int) -> asyncio.subprocess.Process | None:
        # H.264 signals rotation via WXCM header flags (zero pixel transpose); JPEG rotates pixels upright.
        filter_rot = rotation_deg if self.codec == "jpeg" else 0
        sig = (src_w, src_h, filter_rot)
        if (
            not self._force_kf
            and self._proc is not None
            and self._proc.returncode is None
            and self._proc_sig == sig
        ):
            return self._proc
        self._force_kf = False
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
            filters.append(f"scale={enc_w}:{enc_h}")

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
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-profile:v", "baseline",
                "-g", str(gop),
                "-keyint_min", str(self.max_fps),
                "-b:v", f"{kbps}k",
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
                "-q:v", "7",
                "-flush_packets", "1",
                "-f", "image2pipe",
                "pipe:1",
            ])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._proc = proc
        self._proc_sig = sig
        self._reader_task = asyncio.create_task(self._reader_loop(proc, self.codec))
        return proc

    async def _writer_loop(self) -> None:
        min_interval = 1.0 / max(1, self.max_fps)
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
                now = time.monotonic()
                wait = min_interval - (now - last_sent)
                if wait > 0.002:
                    await asyncio.sleep(wait)
                    if self._latest is not None:
                        item = self._latest
                        self._latest = None
                raw, sw, sh, rot = item
                self._cur_rot = rot
                proc = await self._ensure_proc(sw, sh, rot)
                if proc is None or proc.stdin is None:
                    continue
                try:
                    proc.stdin.write(raw)
                    await proc.stdin.drain()
                    last_sent = time.monotonic()
                except (ConnectionError, BrokenPipeError, OSError):
                    await self._stop_proc()
        except asyncio.CancelledError:
            raise

    async def _emit_packet(self, kind: int, flags: int, payload: bytes) -> None:
        if payload and len(payload) <= WXCM_MAX_VIDEO_PAYLOAD and not self._closed:
            await self.on_packet(kind, flags, payload)

    async def _reader_loop(self, proc: asyncio.subprocess.Process, codec: str) -> None:
        assert proc.stdout is not None
        read_task: asyncio.Task[bytes] | None = None
        try:
            if codec == "h264":
                splitter = AnnexBSplitter()
                read_task = asyncio.create_task(proc.stdout.read(65536))
                while not self._closed:
                    chunk = await read_task
                    if not chunk:
                        read_task = None
                        for au, is_kf in splitter.flush():
                            fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._cur_rot)
                            await self._emit_packet(WXCM_KIND_H264, fl, au)
                        break
                    for au, is_kf in splitter.feed(chunk):
                        fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._cur_rot)
                        await self._emit_packet(WXCM_KIND_H264, fl, au)
                    # Start next read without cancelling on timeout (safe on Windows Proactor IOCP & Linux epoll).
                    read_task = asyncio.create_task(proc.stdout.read(65536))
                    done, _ = await asyncio.wait({read_task}, timeout=0.005)
                    if not done:
                        for au, is_kf in splitter.flush_if_vcl():
                            fl = (0x01 if is_kf else 0x00) | rotation_to_wxcm_flag(self._cur_rot)
                            await self._emit_packet(WXCM_KIND_H264, fl, au)
            else:
                jpg_splitter = MjpegSplitter()
                while not self._closed:
                    chunk = await proc.stdout.read(65536)
                    if not chunk:
                        break
                    for jpg in jpg_splitter.feed(chunk):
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
        reader, self._reader_task = self._reader_task, None
        await _terminate_proc(proc)
        if reader is not None and not reader.done() and reader is not asyncio.current_task():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader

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
