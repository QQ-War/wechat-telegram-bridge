"""Bidirectional sticker conversion between Telegram and WeChat.

Telegram -> WeChat (native sticker, type=47):
  - static stickers (.webp, 1-frame .tgs, 1-frame .gif) -> <= 512px <= 1 MB RGBA PNG (full alpha kept)
  - animated stickers (.tgs/.webm/.webp) & GIFs         -> <= 384px <= 1 MB transparent GIF

WeChat -> Telegram (native Telegram sticker):
  - static images / 1-frame WXGF     -> 512 px RGBA .webp
  - animated GIF / WXGF              -> 512 px VP9 .webm (<= 3 s, <= 30 fps, <= 256 KB, alpha kept)
  WXGF is WeChat's HEVC format: colour frames plus a gray alpha-mask stream. agent-wechat's own preview
  of it is a single still frame, so stickers are fetched as the original bytes and decoded here.
"""
from __future__ import annotations

import asyncio
import atexit
import bisect
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .mem import configure_pil_plugins, maybe_trim_memory

if TYPE_CHECKING:  # pragma: no cover
    from PIL import Image, ImageChops, ImageSequence, ImageStat
else:
    Image = ImageChops = ImageSequence = ImageStat = None


def _ensure_pil() -> None:
    """Lazily import Pillow on first sticker, avatar, or video-thumbnail operation."""
    global Image, ImageChops, ImageSequence, ImageStat
    if Image is None:
        from PIL import (
            Image as _Image,
            ImageChops as _ImageChops,
            ImageSequence as _ImageSequence,
            ImageStat as _ImageStat,
        )
        configure_pil_plugins()
        Image, ImageChops, ImageSequence, ImageStat = _Image, _ImageChops, _ImageSequence, _ImageStat

log = logging.getLogger("stickers")

_MEDIA_EXECUTOR_LOCK = threading.Lock()
_MEDIA_EXECUTOR: ThreadPoolExecutor | None = None


def get_media_executor() -> ThreadPoolExecutor:
    """Dedicated bounded thread pool for heavy sticker transcoding and video thumbnail extraction."""
    global _MEDIA_EXECUTOR
    with _MEDIA_EXECUTOR_LOCK:
        if _MEDIA_EXECUTOR is None:
            _MEDIA_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bridge-media")
        return _MEDIA_EXECUTOR


def shutdown_media_executor(*, wait: bool = False) -> None:
    global _MEDIA_EXECUTOR
    with _MEDIA_EXECUTOR_LOCK:
        ex, _MEDIA_EXECUTOR = _MEDIA_EXECUTOR, None
    if ex is not None:
        ex.shutdown(wait=wait)


atexit.register(shutdown_media_executor)


async def run_in_media_executor(fn: Callable, *args):
    """Run a heavy media/transcode function in the isolated 2-worker media executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(get_media_executor(), fn, *args)

STICKER_CACHE_VERSION = 5
STICKER_CACHE_MAX_BYTES = 100 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

WX_STICKER_SIZE = 384
WX_STICKER_STATIC_SIZE = 512
WX_STICKER_MAX_BYTES = 1024 * 1024
WX_STICKER_FAST_BYTES = WX_STICKER_MAX_BYTES
WX_STICKER_MAX_FRAMES = 200
WX_STICKER_MAX_SECONDS = 9.5
MAX_TGS_JSON_BYTES = 5 * 1024 * 1024

_RLOTTIE_CACHE_LOCK = threading.Lock()
_RLOTTIE_CONFIGURED_CLS: object | None = None
_TOOL_CACHE_LOCK = threading.Lock()
_TOOL_CACHE: dict[str, tuple[object, str, str | None]] = {}
_REVERSE_CACHE_MAGIC = b"WXTGV1\n"
_DEFAULT_REVERSE_CACHE: StickerDiskCache | None = None


def wechat_sticker_media_info(data: bytes) -> tuple[str, str]:
    """Return `(mime, filename)` for converted WeChat sticker bytes (`image/png` for static, `image/gif` for animated)."""
    if data.startswith(PNG_MAGIC):
        return "image/png", "sticker.png"
    return "image/gif", "sticker.gif"


def default_fast_bytes(max_edge: int = WX_STICKER_SIZE) -> int:
    """Return the early-stop byte budget for WeChat sticker GIF encoding."""
    del max_edge
    return WX_STICKER_FAST_BYTES


def _static_png_edges(max_edge: int) -> tuple[int, ...]:
    fallbacks = (384, 288, 192)
    return (max_edge, *(edge for edge in fallbacks if edge < max_edge))


def _static_attempts(max_edge: int) -> tuple[tuple[int, int], ...]:
    fallbacks = ((384, 255), (288, 191), (192, 95))
    return ((max_edge, 255), *(step for step in fallbacks if step[0] < max_edge))


def _gif_attempts(duration: float, max_edge: int = WX_STICKER_SIZE,
                  *, video: bool = False) -> tuple[tuple[int, float, int, str, str], ...]:
    """Prioritize crisp target-edge frames and exact 10ms-aligned GIF cadence before reducing colors or size."""
    if video:
        head: tuple[tuple[int, float, int, str, str], ...] = (
            (max_edge, 12.5, 256, "diff", "bayer:bayer_scale=5"),
            (max_edge, 10.0, 256, "diff", "bayer:bayer_scale=5"),
            (max_edge, 1000.0 / 120.0, 192, "diff", "bayer:bayer_scale=4"),
            (max_edge, 1000.0 / 120.0, 128, "diff", "bayer:bayer_scale=4"),
        )
    else:
        head = (
            (max_edge, 1000.0 / 60.0, 256, "diff", "bayer:bayer_scale=5"),
            (max_edge, 12.5, 256, "diff", "bayer:bayer_scale=5"),
            (max_edge, 10.0, 256, "diff", "bayer:bayer_scale=4"),
            (max_edge, 10.0, 192, "diff", "bayer:bayer_scale=4"),
            (max_edge, 1000.0 / 120.0, 128, "diff", "bayer:bayer_scale=3"),
        )
        if duration > 6.0:
            head = head[2:]
        elif duration > 4.5:
            head = head[1:]
    fallbacks = (
        (320, 10.0, 192, "diff", "bayer:bayer_scale=4"),
        (240, 10.0, 128, "diff", "bayer:bayer_scale=3"),
        (176, 1000.0 / 120.0, 96, "diff", "bayer:bayer_scale=3"),
    )
    return head + tuple(step for step in fallbacks if step[0] < max_edge)

TG_STICKER_SIZE = 512
TG_VIDEO_STICKER_MAX_BYTES = 256 * 1024
TG_VIDEO_STICKER_MAX_SECONDS = 3.0
TG_VIDEO_STICKER_MAX_FPS = 30


def find_ffmpeg() -> str | None:
    which_fn = shutil.which
    path_env = os.environ.get("PATH", "")
    with _TOOL_CACHE_LOCK:
        cached = _TOOL_CACHE.get("ffmpeg")
        if cached is not None and cached[0] is which_fn and cached[1] == path_env:
            return cached[2]
    exe = which_fn("ffmpeg")
    if not exe:
        try:  # optional, for running without a system ffmpeg (e.g. local tests on Windows)
            import imageio_ffmpeg
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = None
    with _TOOL_CACHE_LOCK:
        _TOOL_CACHE["ffmpeg"] = (which_fn, path_env, exe)
    return exe


def find_gifsicle() -> str | None:
    which_fn = shutil.which
    path_env = os.environ.get("PATH", "")
    with _TOOL_CACHE_LOCK:
        cached = _TOOL_CACHE.get("gifsicle")
        if cached is not None and cached[0] is which_fn and cached[1] == path_env:
            return cached[2]
    exe = which_fn("gifsicle")
    with _TOOL_CACHE_LOCK:
        _TOOL_CACHE["gifsicle"] = (which_fn, path_env, exe)
    return exe


def on_white(im: Image.Image) -> Image.Image:
    _ensure_pil()
    im = im.convert("RGBA")
    bg = Image.new("RGB", im.size, "white")
    bg.paste(im, mask=im.getchannel("A"))
    return bg


def _tgs_size(anim, max_edge: int) -> tuple[int, int]:
    try:
        orig_w, orig_h = anim.lottie_animation_get_size()
    except Exception:
        orig_w, orig_h = max_edge, max_edge
    return _fit_size(orig_w, orig_h, max_edge)


def _render_tgs_rgba(anim, frame_num: int, width: int, height: int) -> Image.Image:
    _ensure_pil()
    # rlottie renders premultiplied BGRA bytes; unpremultiplying avoids dark halos on translucent pixels.
    buf = anim.lottie_animation_render(frame_num=frame_num, width=width, height=height)
    return Image.frombuffer("RGBa", (width, height), buf, "raw", "BGRa").convert("RGBA")


def _resize_rgba(im: Image.Image, width: int, height: int) -> Image.Image:
    _ensure_pil()
    rgba = im if im.mode == "RGBA" else im.convert("RGBA")
    if rgba.size == (width, height):
        return rgba
    # Premultiply before LANCZOS so transparent (0,0,0,0) pixels do not bleed dark fringes into edges.
    return rgba.convert("RGBa").resize((width, height), Image.LANCZOS).convert("RGBA")


class WxgfUnsupportedError(ValueError):
    """Valid WXGF header whose layout (grid tiling or VVC colour stream) is not decodable as a single HEVC stream."""


_WXGF_MAX_VERSION = 5
_WXGF_MAX_DIMENSION = 4096
_WXGF_MAX_DECODED_PIXELS = 16_777_216
_WXGF_MAX_ATOMS = 256
_WXGF_MAX_NAL_UNITS = 2048
_HEVC_START_CODE_RE = re.compile(rb"\x00\x00\x00\x01|\x00\x00\x01")


def _hevc_nal_header_ok(nal: bytes) -> bool:
    return len(nal) == 2 and not nal[0] & 0x80 and bool(nal[1] & 7) and (nal[0] >> 1) & 0x3F <= 40


def _hevc_starts_ok(stream: bytes) -> bool:
    if not stream:
        return False
    code = 4 if stream[:4] == b"\x00\x00\x00\x01" else 3 if stream[:3] == b"\x00\x00\x01" else 0
    return code != 0 and _hevc_nal_header_ok(stream[code:code + 2])


def _validate_hevc_stream(stream: bytes) -> bool:
    """True when `stream` is a valid Annex-B HEVC picture stream carrying VPS, SPS, PPS and a slice."""
    if not stream:
        return False
    matches = list(_HEVC_START_CODE_RE.finditer(stream))
    if not matches or matches[0].start() != 0 or len(matches) > _WXGF_MAX_NAL_UNITS:
        return False
    vps = sps = pps = picture = False
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(stream)
        if end - start < 2:
            return False
        b0, b1 = stream[start], stream[start + 1]
        if (b0 & 0x80) != 0 or (b1 & 7) == 0:
            return False
        kind = (b0 >> 1) & 0x3F
        if kind > 40:
            return False
        if kind <= 31:
            picture = True
        elif kind == 32:
            vps = True
        elif kind == 33:
            sps = True
        elif kind == 34:
            pps = True
    return vps and sps and pps and picture


def _parse_wxgf_container_meta(data: bytes) -> tuple[list[bytes], list[bytes], list[int]]:
    """Parse a WXGF container (versions 0 to 5) into `(colour_frames, alpha_frames, durations_ms)`.

    Follows official Linux WeChat / agent-wechat `wxgf_container.rs`:
    - Header: `wxgf`, u8 header len, MSB-first bit fields (version 0..=5, width, height,
      frame_count - 1, v2+ progressive flag, loop count, alpha/duration/disposal/palette flags).
    - v0/v1: optional palette, then frame records without per-frame headers.
    - v2..=5: tagged atom stream ending at a zero byte (grid tiling atoms 2/11 and VVC atom 9 with
      nonzero mode raise `WxgfUnsupportedError`), then frame records with 5/9/13-byte headers.
    - Each frame carries optional duration/disposal, optional i32-BE length-prefixed alpha payload,
      and an i32-BE length-prefixed HEVC colour payload. Non-HEVC alpha payloads (e.g. JBIG) are
      omitted so colour frames still decode cleanly.
    """
    if len(data) < 15 or not data.startswith(b"wxgf"):
        raise ValueError("wxgf_invalid")
    header_len = data[4]
    if not 15 <= header_len < len(data):
        raise ValueError("wxgf_invalid")

    hdr = data[:header_len]
    bit_pos = 5 * 8

    def read_bits(count: int) -> int:
        nonlocal bit_pos
        if bit_pos + count > header_len * 8:
            raise ValueError("wxgf_invalid")
        val = 0
        for _ in range(count):
            val = (val << 1) | ((hdr[bit_pos >> 3] >> (7 - (bit_pos & 7))) & 1)
            bit_pos += 1
        return val

    version = read_bits(16)
    if version > _WXGF_MAX_VERSION:
        raise ValueError("wxgf_invalid")
    width = read_bits(16)
    height = read_bits(16)
    if (
        width <= 0 or height <= 0
        or width > _WXGF_MAX_DIMENSION or height > _WXGF_MAX_DIMENSION
        or width * height > _WXGF_MAX_DECODED_PIXELS
    ):
        raise ValueError("image_decode_limit")
    frame_count = read_bits(16) + 1
    if version == 0:
        progressive = False
    elif version == 1:
        progressive = True
    else:
        progressive = read_bits(8) >= 1
    _loop_count = read_bits(16)
    has_alpha = read_bits(1) == 1
    if has_alpha:
        _alpha_type = read_bits(7)
    fixed_duration = read_bits(1) == 1
    fixed_duration_ms = read_bits(16) if fixed_duration else 0
    fixed_disposal = read_bits(1) == 1
    if fixed_disposal:
        _disposal = read_bits(2)
    palette_len = (3 << read_bits(4)) if read_bits(1) == 1 else 0

    pos = header_len
    n = len(data)

    def take(count: int) -> bytes:
        nonlocal pos
        end = pos + count
        if count < 0 or end > n:
            raise ValueError("wxgf_invalid")
        out = data[pos:end]
        pos = end
        return out

    def read_u8() -> int:
        return take(1)[0]

    def read_u16() -> int:
        return int.from_bytes(take(2), "big")

    def read_i32_len() -> int:
        v = int.from_bytes(take(4), "big", signed=True)
        if v < 0:
            raise ValueError("wxgf_invalid")
        return v

    def read_payload() -> bytes:
        return take(read_i32_len())

    if version >= 2:
        unsupported = False
        for _ in range(_WXGF_MAX_ATOMS):
            if pos >= n:
                raise ValueError("wxgf_invalid")
            first = data[pos]
            if first == 0:
                break
            pos += 1
            atom_id = read_u16() if first == 0xFF else first
            if read_u8() > _WXGF_MAX_VERSION:
                raise ValueError("wxgf_invalid")
            len_tag = read_u8()
            if len_tag == 0:
                atom_len = read_u16()
            elif len_tag == 1:
                atom_len = read_i32_len()
            else:
                atom_len = len_tag
            payload = take(atom_len)
            if atom_id in (2, 11):
                unsupported = True
            elif atom_id == 9 and payload and payload[0] != 0:
                unsupported = True
            elif atom_id == 7:
                raise ValueError("wxgf_invalid")
        else:
            raise ValueError("wxgf_partition_limit")
        if unsupported:
            raise WxgfUnsupportedError("wxgf_unsupported")
    elif palette_len:
        take(palette_len)

    colour: list[bytes] = []
    alpha: list[bytes] = []
    durations_ms: list[int] = []
    for _ in range(frame_count):
        if version >= 2:
            if read_u8() != 0 or read_u8() > _WXGF_MAX_VERSION or read_u8() > 3:
                raise ValueError("wxgf_invalid")
            size_sel = read_u16()
            if size_sel == 0:
                take(4)
            elif size_sel == 1:
                take(8)
        if not fixed_duration:
            durations_ms.append(read_u16())
        else:
            durations_ms.append(fixed_duration_ms)
        if not fixed_disposal:
            take(1)
        if has_alpha:
            alpha.append(read_payload())
        if version >= 2 and progressive:
            take(1)
        colour.append(read_payload())

    if not colour or not colour[0]:
        raise ValueError("wxgf_partition_missing")
    if not _validate_hevc_stream(colour[0]):
        raise ValueError("wxgf_invalid")
    if alpha and not (
        len(alpha) == len(colour)
        and _validate_hevc_stream(alpha[0])
        and all(_hevc_starts_ok(a) for a in alpha[1:])
    ):
        alpha = []
    return colour, alpha, durations_ms


def _parse_wxgf_container(data: bytes) -> tuple[list[bytes], list[bytes]]:
    """Parse a WXGF container (versions 0 to 5) into `(colour_frames, alpha_frames)`."""
    colour, alpha, _ = _parse_wxgf_container_meta(data)
    return colour, alpha


def _wxgf_container_fps(data: bytes) -> float | None:
    """Derive frame rate from explicit WXGF container frame durations when unambiguous, else None."""
    try:
        colour, _, durations_ms = _parse_wxgf_container_meta(data)
    except ValueError:
        return None
    if len(colour) <= 1 or len(durations_ms) != len(colour) or not all(d > 0 for d in durations_ms):
        return None
    avg_ms = sum(durations_ms) / len(durations_ms)
    if avg_ms <= 0:
        return None
    fps = 1000.0 / avg_ms
    return fps if 1.0 <= fps <= 120.0 else None


def is_unsupported_wxgf(data: bytes) -> bool:
    """True when `data` is a valid WXGF container using an unsupported layout (grid tiling or VVC)."""
    try:
        _parse_wxgf_container(data)
    except WxgfUnsupportedError:
        return True
    except ValueError:
        return False
    return False


def _wxgf_all_partitions(data: bytes) -> list[bytes]:
    """Legacy fallback scanner for simplified v2 WXGF streams without per-frame container headers."""
    if len(data) < 15 or not data.startswith(b"wxgf") or data[5:7] != b"\x00\x02" or not 15 <= data[4] < len(data):
        raise ValueError("not a wxgf v2 image")
    parts: list[bytes] = []
    pos = data[4] + 4
    while pos < len(data):
        code = 4 if data[pos:pos + 4] == b"\0\0\0\x01" else 3 if data[pos:pos + 3] == b"\0\0\x01" else 0
        if not code:
            pos += 1
            continue
        length = int.from_bytes(data[pos - 4:pos], "big")
        end = pos + length
        nal = data[pos + code:pos + code + 2]
        ok = length >= code + 2 and end <= len(data) and _hevc_nal_header_ok(nal)
        if ok and not parts:
            ok = 32 <= (nal[0] >> 1) & 0x3F <= 34
        if not ok:
            pos += 1
            continue
        parts.append(data[pos:end])
        pos = end
    if not parts:
        raise ValueError("wxgf image has no HEVC partition")
    return parts


def _wxgf_legacy_v2_streams(data: bytes) -> tuple[list[bytes], list[bytes]]:
    parts = _wxgf_all_partitions(data)
    chroma = [_hevc_sps_chroma_format(p) for p in parts]
    if not any(c == 0 for c in chroma):
        return parts, []
    if all(c is not None for c in chroma):
        return (
            [p for p, c in zip(parts, chroma, strict=True) if c != 0],
            [p for p, c in zip(parts, chroma, strict=True) if c == 0],
        )
    mask_parity = {i % 2 for i, c in enumerate(chroma) if c == 0}
    colour_parity = {i % 2 for i, c in enumerate(chroma) if c is not None and c != 0}
    if len(mask_parity) != 1 or mask_parity & colour_parity:
        raise ValueError("wxgf mask and colour frames do not alternate")
    mp = mask_parity.pop()
    colour = [p for i, p in enumerate(parts) if i % 2 != mp]
    if not colour:
        raise ValueError("wxgf image has no colour frames")
    return colour, [p for i, p in enumerate(parts) if i % 2 == mp]


def _wxgf_partition(data: bytes) -> bytes:
    """First frame's HEVC colour stream of a WeChat WXGF (v0..=v5) image, as Annex B bytes."""
    colour, _ = _wxgf_streams(data)
    return colour[0]


def _parse_hevc_sps_chroma(rbsp: bytes) -> int | None:
    bits = "".join(f"{b:08b}" for b in rbsp[:64])
    pos = 0

    def u(n: int) -> int:
        nonlocal pos
        if pos + n > len(bits):
            raise ValueError("truncated SPS")
        v = int(bits[pos:pos + n], 2) if n else 0
        pos += n
        return v

    def ue() -> int:
        zeros = 0
        while u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-golomb")
        return (1 << zeros) - 1 + u(zeros)

    try:
        u(4)                      # sps_video_parameter_set_id
        max_sub_layers = u(3)     # sps_max_sub_layers_minus1
        u(1)                      # sps_temporal_id_nesting_flag
        u(96)                     # general profile_tier_level
        flags = [(u(1), u(1)) for _ in range(max_sub_layers)]
        if max_sub_layers:
            u(2 * (8 - max_sub_layers))
        for profile_present, level_present in flags:
            u(88 * profile_present + 8 * level_present)
        ue()                      # sps_seq_parameter_set_id
        return ue()               # chroma_format_idc
    except ValueError:
        return None


def _hevc_sps_chroma_format(partition: bytes) -> int | None:
    """chroma_format_idc of the first SPS in an Annex B partition (0 = monochrome mask), or None without one."""
    for m in re.finditer(rb"\x00\x00\x01", partition):
        start = m.end()
        if len(partition) < start + 2 or (partition[start] >> 1) & 0x3F != 33:
            continue
        end = partition.find(b"\x00\x00\x01", start)
        rbsp = re.sub(rb"\x00\x00\x03", b"\x00\x00", partition[start + 2:end if end != -1 else len(partition)])
        return _parse_hevc_sps_chroma(rbsp)
    return None


def _wxgf_streams(data: bytes) -> tuple[list[bytes], list[bytes]]:
    """Split a WXGF (v0..=v5) into `(colour_partitions, alpha_mask_partitions)`, one per frame."""
    try:
        return _parse_wxgf_container(data)
    except WxgfUnsupportedError:
        raise
    except ValueError:
        if len(data) >= 15 and data.startswith(b"wxgf") and data[5:7] == b"\x00\x02":
            return _wxgf_legacy_v2_streams(data)
        raise


_TBR_RE = re.compile(r"Video:.*?([\d.]+) tbr")
WX_ANIMATION_DEFAULT_FPS = 25.0


def _hevc_frame_rate(path: str, ffmpeg: str) -> float:
    """Frame rate from the stream's VUI timing (ffmpeg's `tbr` for raw HEVC), else ffmpeg's 25 fps default."""
    res = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-f", "hevc", "-i", path, "-map", "0:v:0",
                          "-c", "copy", "-f", "null", "-"],
                         capture_output=True, text=True, errors="replace", timeout=30)
    m = _TBR_RE.search(res.stderr or "")
    try:
        rate = float(m.group(1)) if m else 0.0
    except ValueError:
        rate = 0.0
    return rate if 1.0 <= rate <= 120.0 else WX_ANIMATION_DEFAULT_FPS


def wxgf_to_tg_sticker(data: bytes, ffmpeg: str) -> tuple[str, bytes, dict]:
    """Decode a (possibly animated, possibly transparent) wxgf into a Telegram sticker.

    Returns ("video", webm, {"w", "h", "duration"}) for animations and ("static", webp, {"w", "h"}) otherwise."""
    colour, mask = _wxgf_streams(data)
    width, height = int.from_bytes(data[7:9], "big"), int.from_bytes(data[9:11], "big")
    with tempfile.TemporaryDirectory() as tmp:
        colour_path, mask_path = os.path.join(tmp, "colour.hevc"), os.path.join(tmp, "mask.hevc")
        with open(colour_path, "wb") as f:
            f.write(b"".join(colour))
        if mask:
            with open(mask_path, "wb") as f:
                f.write(b"".join(mask))
        animated = len(colour) > 1
        if animated:
            fps = _wxgf_container_fps(data) or _hevc_frame_rate(colour_path, ffmpeg)
        else:
            fps = WX_ANIMATION_DEFAULT_FPS
        # Odd canvases decode one pixel larger in 4:2:0 HEVC; crop back to the header's canvas.
        crop = f"crop='min(iw,{width})':'min(ih,{height})':0:0," if width and height else ""

        def inputs(with_mask: bool) -> list[str]:
            args = ["-framerate", f"{fps:g}", "-f", "hevc", "-i", colour_path]
            if with_mask:
                args += ["-framerate", f"{fps:g}", "-f", "hevc", "-i", mask_path]
            return args

        def merge(with_mask: bool) -> str:
            # The mask's luma is the alpha channel (white = opaque).
            return "[0:v][1:v]alphamerge," if with_mask else "[0:v]format=rgba,"

        attempts = (True, False) if mask else (False,)
        for with_mask in attempts:
            if animated:
                out_w, out_h = _fit_size(width or TG_STICKER_SIZE, height or TG_STICKER_SIZE, TG_STICKER_SIZE,
                                         even=True, upscale=True)
                graph = (f"{merge(with_mask)}{crop}fps={min(fps, TG_VIDEO_STICKER_MAX_FPS):g},"
                         f"scale={out_w}:{out_h}:flags=lanczos,format=yuva420p[v]")
                webm = _encode_tg_webm(ffmpeg, inputs(with_mask), ["-filter_complex", graph, "-map", "[v]"],
                                       os.path.join(tmp, "out.webm"))
                if webm is not None:
                    duration = min(TG_VIDEO_STICKER_MAX_SECONDS, len(colour) / fps)
                    return "video", webm, {"w": out_w, "h": out_h, "duration": duration}
                continue
            png = os.path.join(tmp, "frame.png")
            res = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                                  *inputs(with_mask), "-filter_complex", f"{merge(with_mask)}{crop}format=rgba[v]",
                                  "-map", "[v]", "-frames:v", "1", png], capture_output=True, timeout=30)
            if res.returncode == 0 and os.path.exists(png):
                _ensure_pil()
                with Image.open(png) as im:
                    im.load()
                    webp, w, h = wechat_image_to_tg_webp(im)
                return "static", webp, {"w": w, "h": h}
            log.info("wxgf still decode failed (mask=%s): %s", with_mask, res.stderr.decode(errors="replace")[-300:])
    if animated:
        # The video path failed (e.g. the webm stays over Telegram's size cap): fall back to a still.
        webp, w, h = wechat_image_to_tg_webp(wxgf_to_image(data, ffmpeg))
        return "static", webp, {"w": w, "h": h}
    raise ValueError("wxgf decode failed")


def wxgf_to_web_image(data: bytes, ffmpeg: str, *, max_edge: int = 384) -> tuple[bytes, str]:
    """Decode a WeChat wxgf image/sticker into browser-ready bytes + MIME (`image/gif` or `image/png`).

    Preserves alpha transparency for both static (PNG) and animated (GIF) wxgf stickers so the
    Telegram Mini App chat-history viewer renders stickers cleanly in light and dark themes.
    """
    colour, mask = _wxgf_streams(data)
    width, height = int.from_bytes(data[7:9], "big"), int.from_bytes(data[9:11], "big")
    with tempfile.TemporaryDirectory() as tmp:
        colour_path, mask_path = os.path.join(tmp, "colour.hevc"), os.path.join(tmp, "mask.hevc")
        with open(colour_path, "wb") as f:
            f.write(b"".join(colour))
        if mask:
            with open(mask_path, "wb") as f:
                f.write(b"".join(mask))
        animated = len(colour) > 1
        if animated:
            fps = _wxgf_container_fps(data) or _hevc_frame_rate(colour_path, ffmpeg)
        else:
            fps = WX_ANIMATION_DEFAULT_FPS
        crop = f"crop='min(iw,{width})':'min(ih,{height})':0:0," if width and height else ""
        scale = (
            f"scale='min(iw,{max_edge})':'min(ih,{max_edge})':force_original_aspect_ratio=decrease:flags=lanczos,"
            if max_edge > 0 else ""
        )

        def inputs(with_mask: bool) -> list[str]:
            args = ["-framerate", f"{fps:g}", "-f", "hevc", "-i", colour_path]
            if with_mask:
                args += ["-framerate", f"{fps:g}", "-f", "hevc", "-i", mask_path]
            return args

        def merge(with_mask: bool) -> str:
            return "[0:v][1:v]alphamerge," if with_mask else "[0:v]format=rgba,"

        attempts = (True, False) if mask else (False,)
        for with_mask in attempts:
            if animated:
                gif_path = os.path.join(tmp, "out.gif")
                out_fps = min(fps, 15.0)
                pal_vf = _gif_palette_vf(
                    256, "diff", "bayer:bayer_scale=5", transparent=with_mask,
                    width=min(width, max_edge) if width else max_edge,
                    height=min(height, max_edge) if height else max_edge,
                    n_frames=len(colour),
                )
                graph = f"{merge(with_mask)}{crop}fps={out_fps:g},{scale}format=rgba,{pal_vf}[v]"
                res = subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                     *inputs(with_mask), "-t", "10", "-filter_complex", graph,
                     "-map", "[v]", "-loop", "0", gif_path],
                    capture_output=True, timeout=60,
                )
                if res.returncode == 0 and os.path.exists(gif_path) and os.path.getsize(gif_path) > 0:
                    with open(gif_path, "rb") as f:
                        return f.read(), "image/gif"
                log.info("wxgf web gif decode failed (mask=%s): %s", with_mask, res.stderr.decode(errors="replace")[-300:])
                continue

            png_path = os.path.join(tmp, "frame.png")
            res = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 *inputs(with_mask), "-filter_complex", f"{merge(with_mask)}{crop}{scale}format=rgba[v]",
                 "-map", "[v]", "-frames:v", "1", png_path],
                capture_output=True, timeout=30,
            )
            if res.returncode == 0 and os.path.exists(png_path) and os.path.getsize(png_path) > 0:
                with open(png_path, "rb") as f:
                    return f.read(), "image/png"
            log.info("wxgf web png decode failed (mask=%s): %s", with_mask, res.stderr.decode(errors="replace")[-300:])

    # Fallback: decode first frame via the simplest single-partition HEVC path.
    _ensure_pil()
    im = wxgf_to_image(data, ffmpeg)
    buf = io.BytesIO()
    im.convert("RGBA").save(buf, "PNG")
    return buf.getvalue(), "image/png"


def wxgf_to_image(data: bytes, ffmpeg: str) -> Image.Image:
    """First frame of a WeChat wxgf image (used for avatars and stickers that come in this format)."""
    _ensure_pil()
    with tempfile.TemporaryDirectory() as tmp:
        src, out = os.path.join(tmp, "in.hevc"), os.path.join(tmp, "out.png")
        with open(src, "wb") as f:
            f.write(_wxgf_partition(data))
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "hevc", "-i", src,
                        "-frames:v", "1", out], check=True, capture_output=True, timeout=30)
        with Image.open(out) as im:
            im.load()
            return im.copy()


def _fit_size(w: int, h: int, max_edge: int, *, even: bool = False, upscale: bool = False) -> tuple[int, int]:
    w, h = max(1, w), max(1, h)
    longest = max(w, h)
    if not upscale and longest <= max_edge:
        nw, nh = w, h
    else:
        scale = max_edge / longest
        nw = max(1, round(w * scale))
        nh = max(1, round(h * scale))
    if even:
        nw = max(2, min(max_edge if max_edge % 2 == 0 else max_edge - 1, (nw // 2) * 2 or 2))
        nh = max(2, min(max_edge if max_edge % 2 == 0 else max_edge - 1, (nh // 2) * 2 or 2))
    return nw, nh


def _rgba_frame_to_pal(im: Image.Image, max_colors: int = 255) -> tuple[Image.Image, bool]:
    _ensure_pil()
    im = im.convert("RGBA")
    alpha = im.getchannel("A")
    has_alpha = alpha.getextrema()[0] < 128
    if not has_alpha:
        return im.convert("RGB").quantize(colors=min(256, max_colors + 1), method=Image.Quantize.MEDIANCUT), False
    mask = alpha.point(lambda a: 255 if a < 128 else 0)
    pal = im.convert("RGB").quantize(colors=min(255, max_colors), method=Image.Quantize.MEDIANCUT)
    p = pal.getpalette() or []
    if len(p) < 768:
        p = p + [0] * (768 - len(p))
        pal.putpalette(p)
    pal.paste(255, mask=mask)
    pal.info["transparency"] = 255
    return pal, True


def _rgba_to_transparent_gif_pillow(frames: list[tuple[Image.Image, int]], max_edge: int = WX_STICKER_SIZE,
                                    max_colors: int = 255) -> bytes:
    _ensure_pil()
    pals: list[Image.Image] = []
    durations: list[int] = []
    scaled: list[tuple[Image.Image, int]] = []
    for frame, delay_ms in frames:
        im = frame.convert("RGBA")
        if max(im.size) > max_edge:
            w, h = _fit_size(im.size[0], im.size[1], max_edge)
            im = _resize_rgba(im, w, h)
        scaled.append((im, delay_ms))
    any_alpha = _rgba_frames_have_alpha([im for im, _ in scaled])
    for im, delay_ms in scaled:
        if any_alpha and len(scaled) > 1:
            im = _ensure_frame_translucent(im, im.size[0], im.size[1])  # type: ignore[assignment]
        pal, has_alpha = _rgba_frame_to_pal(im, max_colors=max_colors)
        any_alpha = any_alpha or has_alpha
        pals.append(pal)
        durations.append(max(20, delay_ms or 50))
    out = io.BytesIO()
    kw: dict = {"disposal": 2}
    if any_alpha:
        kw["transparency"] = 255
    if len(pals) == 1:
        pals[0].save(out, "GIF", **kw)
    else:
        pals[0].save(out, "GIF", save_all=True, append_images=pals[1:], duration=durations, loop=0, **kw)
    return out.getvalue()


_ALPHA_KEEP_LUT = [0 if a < 128 else 255 for a in range(256)]
_ZERO_ALPHA_KEEP_LUT = [0 if a == 0 else 255 for a in range(256)]
_OPAQUE_ALPHA_TABLE = bytes(range(128, 256))
_GIFSICLE_MAX_INPUT_BYTES = int(WX_STICKER_MAX_BYTES * 1.32)


def _clean_png_rgba(im: Image.Image) -> Image.Image:
    """Prepare a still sticker for PNG: RGB when opaque, or RGBA with only alpha==0 RGB zeroed.

    Preserves every semi-transparent pixel (`1 <= alpha <= 254`) untouched so soft edges,
    anti-aliasing, and drop shadows survive intact on WeChat (`agent-wechat >= 4.9.0`, #1284).
    """
    _ensure_pil()
    rgba = im if im.mode == "RGBA" else im.convert("RGBA")
    alpha = rgba.getchannel("A")
    lo, _ = alpha.getextrema()
    if lo == 255:
        return rgba.convert("RGB")
    if lo > 0:
        return rgba
    clean = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    clean.paste(rgba, mask=alpha.point(_ZERO_ALPHA_KEEP_LUT))
    return clean


def _save_png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True, compress_level=9)
    return buf.getvalue()


def _clean_rgba_alpha(im: Image.Image) -> Image.Image:
    """Zero RGB on sub-128 alpha pixels so faint edge halos and invisible jitter vanish cleanly."""
    _ensure_pil()
    rgba = im if im.mode == "RGBA" else im.convert("RGBA")
    alpha = rgba.getchannel("A")
    lo, _ = alpha.getextrema()
    if lo >= 128:
        return rgba
    clean = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    clean.paste(rgba, mask=alpha.point(_ALPHA_KEEP_LUT))
    return clean


def _frame_has_transparency(frame: Image.Image | bytes) -> bool:
    _ensure_pil()
    if isinstance(frame, Image.Image):
        rgba = frame if frame.mode == "RGBA" else frame.convert("RGBA")
        lo, _ = rgba.getchannel("A").getextrema()
        return lo < 128
    return len(frame) >= 4 and bool(frame[3::4].translate(None, _OPAQUE_ALPHA_TABLE))


def _ensure_frame_translucent(frame: Image.Image | bytes, width: int, height: int) -> Image.Image | bytes:
    """Ensure an all-opaque frame inside a transparent animation has 1 transparent corner pixel.

    FFmpeg's GIF encoder (libavcodec/gif.c) checks translucency per frame: an all-opaque flash/zoom
    frame inside a transparent sticker otherwise gets `GCE_DISPOSAL_INPLACE` (leaving its solid
    white/black background stuck behind all subsequent transparent frames) and bogus `transdiff`
    against the already-disposed previous frame.
    """
    if width <= 0 or height <= 0 or _frame_has_transparency(frame):
        return frame
    if isinstance(frame, Image.Image):
        im = frame.convert("RGBA") if frame.mode != "RGBA" else frame.copy()
        im.putpixel((0, 0), (0, 0, 0, 0))
        return im
    if len(frame) >= 4:
        buf = bytearray(frame)
        buf[0:4] = b"\x00\x00\x00\x00"
        return bytes(buf)
    return frame


def _rgba_frames_have_alpha(frames: Sequence[Image.Image | bytes]) -> bool:
    return any(_frame_has_transparency(frame) for frame in frames)


def _dedup_sampled_frames(
    indices: list[int],
    total_cs: int,
    width: int,
    height: int,
    get_pil: Callable[[int, int, int], Image.Image],
    *,
    max_diff_thresh: int,
    rms_thresh: float,
) -> tuple[list[int], list[Image.Image], list[int]]:
    """Collapse consecutive identical or visually still sampled frames and accumulate their durations."""
    _ensure_pil()
    n_out = len(indices)
    kept_indices: list[int] = []
    kept_pils: list[Image.Image] = []
    kept_cs: list[int] = []

    for i, idx in enumerate(indices):
        dur_cs = max(2, round((i + 1) * total_cs / n_out) - round(i * total_cs / n_out))
        if kept_indices and idx == kept_indices[-1]:
            kept_cs[-1] = min(65535, kept_cs[-1] + dur_cs)
            continue
        im = get_pil(idx, width, height)
        if kept_pils:
            diff = ImageChops.difference(im, kept_pils[-1])
            max_diff = max(hi for _, hi in diff.getextrema())
            same = max_diff == 0 or (
                max_diff_thresh > 0
                and max_diff <= max_diff_thresh
                and max(ImageStat.Stat(diff).rms) <= rms_thresh
            )
            if same and kept_cs[-1] + dur_cs <= 65535:
                kept_cs[-1] += dur_cs
                continue
        kept_indices.append(idx)
        kept_pils.append(im)
        kept_cs.append(dur_cs)
    return kept_indices, kept_pils, kept_cs


def _skip_gif_subblocks(buf: bytearray, pos: int) -> int:
    while pos < len(buf):
        size = buf[pos]
        pos += 1
        if size == 0:
            return pos
        pos += size
    return pos


def _set_gif_frame_delays(gif_bytes: bytes, delays_cs: list[int]) -> bytes:
    """Patch GIF Graphic Control Extension per-frame centisecond delays without re-encoding pixels."""
    if len(delays_cs) <= 1 or len(gif_bytes) < 14 or gif_bytes[:6] not in (b"GIF87a", b"GIF89a"):
        return gif_bytes
    out = bytearray(gif_bytes)
    pos = 13
    packed = out[10]
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    offsets: list[int] = []
    while pos < len(out):
        tag = out[pos]
        if tag == 0x3B:
            break
        if tag == 0x21:
            if pos + 7 < len(out) and out[pos + 1] == 0xF9 and out[pos + 2] == 4:
                offsets.append(pos + 4)
                pos += 8
            else:
                pos = _skip_gif_subblocks(out, pos + 2)
        elif tag == 0x2C:
            if pos + 10 >= len(out):
                return gif_bytes
            ipacked = out[pos + 9]
            pos += 10
            if ipacked & 0x80:
                pos += 3 * (1 << ((ipacked & 0x07) + 1))
            pos += 1
            pos = _skip_gif_subblocks(out, pos)
        else:
            return gif_bytes
    if len(offsets) != len(delays_cs):
        return gif_bytes
    for off, delay in zip(offsets, delays_cs, strict=True):
        cs = max(2, min(65535, delay))
        out[off] = cs & 0xFF
        out[off + 1] = (cs >> 8) & 0xFF
    return bytes(out)


def _gif_palette_vf(
    max_colors: int,
    stats_mode: str,
    dither: str,
    *,
    transparent: bool = True,
    width: int = 0,
    height: int = 0,
    n_frames: int = 1,
) -> str:
    use_opts = f"dither={dither}" + (":alpha_threshold=128" if transparent else "")
    if stats_mode == "single":
        use_opts = "new=1:" + use_opts
    else:
        use_opts = "diff_mode=rectangle:" + use_opts
    reserve = 1 if transparent else 0
    # Point-sample [s0] by 2x on multi-frame >=128px animations: nearest-neighbor keeps exact
    # source RGB values (zero blended colors) while cutting palettegen histogram work ~4x.
    s0_scale = (
        "scale=iw/2:ih/2:flags=neighbor,"
        if stats_mode != "single" and n_frames >= 8 and width >= 128 and height >= 128
        else ""
    )
    return (f"split[s0][s1];[s0]{s0_scale}palettegen=max_colors={max_colors}:reserve_transparent={reserve}:stats_mode={stats_mode}[p];"
            f"[s1][p]paletteuse={use_opts}")


def _ffmpeg_rgba_to_gif(frames: Sequence[Image.Image | bytes], width: int, height: int, fps: float, ffmpeg: str,
                        *, max_colors: int = 256, stats_mode: str = "full",
                        dither: str = "none") -> bytes:
    _ensure_pil()
    transparent = _rgba_frames_have_alpha(frames)
    vf = _gif_palette_vf(
        max_colors, stats_mode, dither, transparent=transparent,
        width=width, height=height, n_frames=len(frames),
    )
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out.gif")
        err_path = os.path.join(tmp, "ffmpeg.err")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}", "-r", f"{fps:g}", "-i", "pipe:0",
               "-vf", vf, "-loop", "0", out]
        with open(err_path, "wb") as err_f:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err_f)
            timed_out = False

            def _kill_on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(120.0, _kill_on_timeout)
            timer.start()
            try:
                if proc.stdin is None:
                    raise RuntimeError("ffmpeg subprocess missing stdin pipe")
                try:
                    multi_trans = transparent and len(frames) > 1
                    for frame in frames:
                        if multi_trans:
                            frame = _ensure_frame_translucent(frame, width, height)
                        raw = (frame if frame.mode == "RGBA" else frame.convert("RGBA")).tobytes() if isinstance(frame, Image.Image) else frame
                        proc.stdin.write(raw)
                except BrokenPipeError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                returncode = proc.wait()
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            finally:
                timer.cancel()
        if timed_out:
            raise subprocess.TimeoutExpired(cmd, 120)
        if returncode != 0:
            with open(err_path, "rb") as err_f:
                stderr = err_f.read().decode(errors="replace").strip()
            raise RuntimeError(stderr or f"ffmpeg exited {returncode}")
        with open(out, "rb") as f:
            return f.read()


def _optimize_gif(data: bytes, target_bytes: int, gifsicle: str | None) -> bytes:
    goal = min(target_bytes, WX_STICKER_MAX_BYTES)
    if not gifsicle or len(data) <= goal or len(data) > _GIFSICLE_MAX_INPUT_BYTES:
        return data
    best = data
    passes: list[tuple[str, ...]] = []
    if len(data) <= int(goal * 1.12):
        passes.append(("-O2",))
    if len(data) > WX_STICKER_MAX_BYTES:
        passes.append(("-O2", "--lossy=30"))
    if not passes:
        return data
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.gif")
        out = os.path.join(tmp, "out.gif")
        with open(src, "wb") as f:
            f.write(data)
        for flags in passes:
            if flags[-1].startswith("--lossy=") and len(best) <= WX_STICKER_MAX_BYTES:
                break
            res = subprocess.run([gifsicle, *flags, src, "-o", out], capture_output=True, timeout=60)
            if res.returncode == 0 and os.path.exists(out):
                with open(out, "rb") as f:
                    opt = f.read()
                if 0 < len(opt) < len(best):
                    best = opt
            if len(best) <= goal:
                break
    return best


def _encode_static_rgba_to_gif(im: Image.Image, max_edge: int, fast_bytes: int, gifsicle: str | None) -> bytes:
    """Encode a single RGBA frame into a <=max_edge <=1MB transparent GIF."""
    cleaned = _clean_rgba_alpha(im)
    out = b""
    for edge, colors in _static_attempts(max_edge):
        out = _optimize_gif(
            _rgba_to_transparent_gif_pillow([(cleaned, 0)], max_edge=edge, max_colors=colors),
            fast_bytes, gifsicle,
        )
        if len(out) <= WX_STICKER_MAX_BYTES:
            return out
    return out


def _encode_static_rgba_to_png(im: Image.Image, max_edge: int, fast_bytes: int, gifsicle: str | None) -> bytes:
    """Encode a single RGBA frame into a <=max_edge <=1MB PNG keeping full 8-bit alpha.

    Steps from lossless RGB/RGBA PNG to indexed 256-color RGBA PNG (multi-level `tRNS` alpha) and smaller
    edges if needed, falling back to transparent GIF only if even a downscaled PNG exceeds 1 MiB.
    """
    _ensure_pil()
    src = im if im.mode == "RGBA" else im.convert("RGBA")
    for edge in _static_png_edges(max_edge):
        scaled = src
        if max(scaled.size) > edge:
            w, h = _fit_size(scaled.size[0], scaled.size[1], edge)
            scaled = _resize_rgba(scaled, w, h)
        prepared = _clean_png_rgba(scaled)
        out = _save_png_bytes(prepared)
        if len(out) <= WX_STICKER_MAX_BYTES:
            return out
        pal_png = _save_png_bytes(prepared.quantize(colors=256, method=Image.Quantize.FASTOCTREE))
        if len(pal_png) <= WX_STICKER_MAX_BYTES:
            return pal_png
    return _encode_static_rgba_to_gif(src, max_edge, fast_bytes, gifsicle)


def _encode_rgba_attempts_to_gif(
    attempts: tuple[tuple[int, float, int, str, str], ...],
    duration: float,
    src_fps: float,
    size_for_edge: Callable[[int], tuple[int, int]],
    sample_indices: Callable[[int], list[int]],
    load_frame: Callable[[int, int, int], Image.Image],
    ffmpeg: str | None,
    gifsicle: str | None,
    *,
    fast_bytes: int | None = None,
    static_max_edge: int | None = None,
    max_diff_thresh: int = 4,
    rms_thresh: float = 0.6,
    precleaned_size: tuple[int, int] | None = None,
    load_static_frame: Callable[[int, int, int], Image.Image] | None = None,
) -> bytes:
    """Encode an RGBA animation using target-edge-first quality preservation, still-frame merging, and fast convergence."""
    pil_cache: dict[tuple[int, int, int], Image.Image] = {}
    cached_size: tuple[int, int] | None = None
    edge_overshoot: tuple[int, int, int, int, int] | None = None
    seen: set[tuple] = set()
    best: bytes | None = None
    best_is_hq = False
    total_cs = max(2, round(duration * 100))
    target_edge = attempts[0][0]
    eff_fast_bytes = default_fast_bytes(target_edge) if fast_bytes is None else fast_bytes
    reach_bytes = _GIFSICLE_MAX_INPUT_BYTES if gifsicle else WX_STICKER_MAX_BYTES

    def get_pil(idx: int, w: int, h: int) -> Image.Image:
        if precleaned_size is not None and (w, h) == precleaned_size:
            return load_frame(idx, w, h)
        key = (w, h, idx)
        if key not in pil_cache:
            pil_cache[key] = _clean_rgba_alpha(load_frame(idx, w, h))
        return pil_cache[key]

    for attempt_idx, (edge, max_fps, colors, stats_mode, dither) in enumerate(attempts):
        is_hq = edge == target_edge and colors == 256
        if best is not None and best_is_hq and not is_hq:
            return best
        w, h = size_for_edge(edge)
        if cached_size is not None and cached_size != (w, h):
            # Attempts step monotonically down in edge size; drop larger cached frames immediately.
            pil_cache.clear()
            edge_overshoot = None
        cached_size = (w, h)
        target_fps = min(max_fps, src_fps, 180.0 / max(duration, 0.1))
        n_out = max(1, min(180, round(duration * target_fps)))
        indices = sample_indices(n_out)
        kept_indices, kept_pils, kept_cs = _dedup_sampled_frames(
            indices, total_cs, w, h, get_pil,
            max_diff_thresh=max_diff_thresh, rms_thresh=rms_thresh,
        )
        # Lottie exports of static stickers often use ip=0, op=1 (totalframe=2 in rlottie) or identical frames.
        if best is None and len(kept_pils) == 1:
            static_edge = max(edge, static_max_edge or edge)
            sw, sh = size_for_edge(static_edge)
            if load_static_frame is not None:
                static_im = load_static_frame(kept_indices[0], sw, sh)
            elif static_edge > edge:
                static_im = load_frame(kept_indices[0], sw, sh)
            else:
                static_im = kept_pils[0]
            eff_static_fast = default_fast_bytes(static_edge) if fast_bytes is None else fast_bytes
            return _encode_static_rgba_to_png(static_im, static_edge, eff_static_fast, gifsicle)
        spec = (w, h, tuple(kept_indices), tuple(kept_cs), colors, stats_mode, dither)
        if spec in seen:
            continue
        seen.add(spec)
        if best is None and edge_overshoot is not None and attempt_idx < len(attempts) - 1:
            ow, oh, ref_bytes, ref_kept, ref_colors = edge_overshoot
            if (w, h) == (ow, oh) and len(kept_pils) <= ref_kept and colors <= ref_colors:
                est = ref_bytes * (len(kept_pils) / ref_kept) * ((colors / ref_colors) ** 0.65) * 0.85
                if est > reach_bytes:
                    continue
        if ffmpeg:
            actual_fps = max(1.0, len(kept_pils) / max(duration, 0.05))
            raw_out = _ffmpeg_rgba_to_gif(kept_pils, w, h, actual_fps, ffmpeg, max_colors=colors,
                                           stats_mode=stats_mode, dither=dither)
            if len(kept_cs) < len(indices) or len(set(kept_cs)) > 1:
                raw_out = _set_gif_frame_delays(raw_out, kept_cs)
        else:
            pil_frames = [(im, cs * 10) for im, cs in zip(kept_pils, kept_cs, strict=True)]
            raw_out = _rgba_to_transparent_gif_pillow(pil_frames, max_edge=edge, max_colors=min(255, colors))
        out = _optimize_gif(raw_out, eff_fast_bytes, gifsicle)
        if len(out) <= WX_STICKER_MAX_BYTES:
            if best is None or len(out) < len(best):
                best, best_is_hq = out, is_hq
            if len(best) <= eff_fast_bytes or not is_hq:
                return best
        else:
            edge_overshoot = (w, h, len(raw_out), max(1, len(kept_pils)), colors)
    if best is not None:
        return best
    raise ValueError("sticker_output_size_limit")


def webp_to_wechat_gif(
    data: bytes,
    ffmpeg: str | None,
    *,
    max_edge: int = WX_STICKER_SIZE,
    static_max_edge: int = WX_STICKER_STATIC_SIZE,
    fast_bytes: int | None = None,
) -> bytes:
    _ensure_pil()
    gifsicle = find_gifsicle()
    with Image.open(io.BytesIO(data)) as im:
        n_frames = getattr(im, "n_frames", 1)
        if n_frames <= 1:
            im.load()
            eff_fast = default_fast_bytes(static_max_edge) if fast_bytes is None else fast_bytes
            return _encode_static_rgba_to_png(im, static_max_edge, eff_fast, gifsicle)

        orig_w, orig_h = im.size
        base_w, base_h = _fit_size(orig_w, orig_h, max_edge)
        src_frames: list[Image.Image] = []
        src_orig_indices: list[int] = []
        ends_ms: list[int] = []
        acc = 0
        max_ms = int(WX_STICKER_MAX_SECONDS * 1000)
        stride = max(1, (n_frames + WX_STICKER_MAX_FRAMES - 1) // WX_STICKER_MAX_FRAMES)
        max_iter_frames = WX_STICKER_MAX_FRAMES * stride
        for frame_idx, frame in enumerate(ImageSequence.Iterator(im)):
            if frame_idx >= max_iter_frames and src_frames:
                break
            frame.load()
            d = max(20, int(frame.info.get("duration") or 50))
            if acc + d > max_ms and src_frames:
                break
            acc += d
            if not src_frames or (frame_idx % stride == 0 and len(src_frames) < WX_STICKER_MAX_FRAMES):
                src_frames.append(_clean_rgba_alpha(_resize_rgba(frame, base_w, base_h)))
                src_orig_indices.append(frame_idx)
                ends_ms.append(acc)
            else:
                ends_ms[-1] = acc

    def load_scaled(idx: int, w: int, h: int) -> Image.Image:
        if (w, h) == (base_w, base_h):
            return src_frames[idx]
        if w > base_w or h > base_h:
            orig_idx = src_orig_indices[idx]
            with Image.open(io.BytesIO(data)) as raw_im:
                if orig_idx:
                    raw_im.seek(orig_idx)
                return _resize_rgba(raw_im, w, h)
        return _resize_rgba(src_frames[idx], w, h)

    def load_static_uncleaned(idx: int, w: int, h: int) -> Image.Image:
        orig_idx = src_orig_indices[idx]
        with Image.open(io.BytesIO(data)) as raw_im:
            if orig_idx:
                raw_im.seek(orig_idx)
            raw_im.load()
            return _resize_rgba(raw_im, w, h)

    duration = max(0.05, acc / 1000.0)
    src_fps = len(src_frames) / duration
    return _encode_rgba_attempts_to_gif(
        _gif_attempts(duration, max_edge),
        duration,
        src_fps,
        lambda edge: _fit_size(orig_w, orig_h, edge),
        lambda n_out: [
            min(len(src_frames) - 1, bisect.bisect_right(ends_ms, (i + 0.5) * acc / n_out))
            for i in range(n_out)
        ],
        load_scaled,
        ffmpeg,
        gifsicle,
        fast_bytes=fast_bytes,
        static_max_edge=static_max_edge,
        precleaned_size=(base_w, base_h),
        load_static_frame=load_static_uncleaned,
    )


def _decompress_tgs_json(data: bytes) -> str:
    """Decompress a `.tgs` gzip payload with a strict upper bound to reject gzip bombs."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        raw = gz.read(MAX_TGS_JSON_BYTES + 1)
    if len(raw) > MAX_TGS_JSON_BYTES:
        raise ValueError("tgs_too_large")
    return raw.decode("utf-8")


def tgs_to_wechat_gif(
    data: bytes,
    ffmpeg: str | None,
    *,
    max_edge: int = WX_STICKER_SIZE,
    static_max_edge: int = WX_STICKER_STATIC_SIZE,
    fast_bytes: int | None = None,
) -> bytes:
    global _RLOTTIE_CONFIGURED_CLS
    from rlottie_python import LottieAnimation
    anim = LottieAnimation.from_data(_decompress_tgs_json(data))
    try:
        if _RLOTTIE_CONFIGURED_CLS is not LottieAnimation:
            with _RLOTTIE_CACHE_LOCK:
                if _RLOTTIE_CONFIGURED_CLS is not LottieAnimation:
                    try:
                        # Flush and disable rlottie's internal C++ model cache so parsed animations do not linger in RAM.
                        anim.lottie_configure_model_cache_size(0)
                    except Exception:
                        pass
                    _RLOTTIE_CONFIGURED_CLS = LottieAnimation
        gifsicle = find_gifsicle()
        total = max(1, anim.lottie_animation_get_totalframe())
        src_fps = anim.lottie_animation_get_framerate() or 30
        if total == 1:
            w, h = _tgs_size(anim, static_max_edge)
            frame = _render_tgs_rgba(anim, 0, w, h)
            eff_fast = default_fast_bytes(static_max_edge) if fast_bytes is None else fast_bytes
            return _encode_static_rgba_to_png(frame, static_max_edge, eff_fast, gifsicle)

        duration = min(WX_STICKER_MAX_SECONDS, total / src_fps)
        usable_src_frames = max(1, min(total, round(duration * src_fps)))
        attempts = _gif_attempts(duration, max_edge)
        base_edge, base_max_fps = attempts[0][0], attempts[0][1]
        base_w, base_h = _tgs_size(anim, base_edge)
        base_fps = min(base_max_fps, src_fps, 180.0 / max(duration, 0.1))
        base_n = max(1, min(180, round(duration * base_fps)))
        lottie_indices = [min(usable_src_frames - 1, int(i * usable_src_frames / base_n)) for i in range(base_n)]
        base_frames: list[Image.Image] = []
        last_fnum = -1
        for fnum in lottie_indices:
            if fnum == last_fnum and base_frames:
                base_frames.append(base_frames[-1])
            else:
                base_frames.append(_clean_rgba_alpha(_render_tgs_rgba(anim, fnum, base_w, base_h)))
                last_fnum = fnum

        def load_scaled(idx: int, w: int, h: int) -> Image.Image:
            if (w, h) == (base_w, base_h):
                return base_frames[idx]
            if w > base_w or h > base_h:
                return _render_tgs_rgba(anim, lottie_indices[idx], w, h)
            return _resize_rgba(base_frames[idx], w, h)

        return _encode_rgba_attempts_to_gif(
            attempts,
            duration,
            src_fps,
            lambda edge: _tgs_size(anim, edge),
            lambda n_out: [min(len(base_frames) - 1, int(i * len(base_frames) / n_out)) for i in range(n_out)],
            load_scaled,
            ffmpeg,
            gifsicle,
            fast_bytes=fast_bytes,
            static_max_edge=static_max_edge,
            precleaned_size=(base_w, base_h),
            load_static_frame=lambda idx, w, h: _render_tgs_rgba(anim, lottie_indices[idx], w, h),
        )
    finally:
        try:
            anim.lottie_animation_destroy()
        except Exception:
            pass


def _read_exact(stream, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = stream.read(size - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def _read_pam_rgba_frames(stream, *, allow_empty: bool = False,
                          clean_alpha: bool = False) -> tuple[list[Image.Image], int, int]:
    _ensure_pil()
    frames: list[Image.Image] = []
    width, height = 0, 0
    while True:
        meta: dict[str, str] = {}
        saw_endhdr = False
        while True:
            line = stream.readline()
            if not line:
                break
            text = line.decode("ascii", errors="replace").strip()
            if text == "ENDHDR":
                saw_endhdr = True
                break
            if " " in text:
                k, v = text.split(None, 1)
                meta[k] = v
        if not saw_endhdr:
            break
        w = int(meta["WIDTH"])
        h = int(meta["HEIGHT"])
        depth = int(meta["DEPTH"])
        size = w * h * depth
        px = _read_exact(stream, size)
        if len(px) < size:
            break
        mode = "RGBA" if depth == 4 else "RGB"
        im = Image.frombytes(mode, (w, h), px)
        if mode != "RGBA":
            im = im.convert("RGBA")
        elif clean_alpha:
            im = _clean_rgba_alpha(im)
        width, height = w, h
        frames.append(im)
    if not frames and not allow_empty:
        raise ValueError("empty_video_stream")
    return frames, width, height


def _decode_pam_rgba_frames(buf: bytes) -> tuple[list[Image.Image], int, int]:
    return _read_pam_rgba_frames(io.BytesIO(buf))


def _decode_video_rgba_frames(
    data: bytes,
    ffmpeg: str,
    *,
    ext: str,
    input_args: tuple[str, ...],
    preserve_alpha: bool,
    max_edge: int,
    base_fps: float,
    path: str | Path | None = None,
) -> tuple[list[Image.Image], int, int]:
    """Decode and scale video frames once into RGBA images so re-attempts avoid repeating video decode."""
    scale = (f"scale='min(iw\\,{max_edge})':'min(ih\\,{max_edge})'"
             ":force_original_aspect_ratio=decrease:flags=lanczos")
    if preserve_alpha:
        vf = f"fps={base_fps:g},format=rgba,premultiply=inplace=1,{scale},unpremultiply=inplace=1,format=rgba"
    else:
        vf = f"fps={base_fps:g},{scale},format=rgba"
    with tempfile.TemporaryDirectory() as tmp:
        err_path = os.path.join(tmp, "ffmpeg.err")
        if path is not None:
            src = str(path)
        else:
            src = os.path.join(tmp, f"in{ext}")
            with open(src, "wb") as f:
                f.write(data)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               *input_args, "-i", src, "-t", f"{WX_STICKER_MAX_SECONDS:g}",
               "-vf", vf, "-c:v", "pam", "-f", "image2pipe", "pipe:1"]
        with open(err_path, "wb") as err_f:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_f)
            timed_out = False

            def _kill_on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(120.0, _kill_on_timeout)
            timer.start()
            try:
                if proc.stdout is None:
                    raise RuntimeError("ffmpeg subprocess missing stdout pipe")
                try:
                    frames, width, height = _read_pam_rgba_frames(
                        proc.stdout, allow_empty=True, clean_alpha=preserve_alpha
                    )
                finally:
                    proc.stdout.close()
                returncode = proc.wait()
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            finally:
                timer.cancel()
        if timed_out:
            raise subprocess.TimeoutExpired(cmd, 120)
        if returncode != 0:
            with open(err_path, "rb") as err_f:
                stderr = err_f.read()
            raise subprocess.CalledProcessError(returncode, cmd, stderr=stderr)
        if not frames:
            raise ValueError("empty_video_stream")
        return frames, width, height


def _transcode_video_to_wechat_gif(
    data: bytes,
    ffmpeg: str,
    *,
    ext: str,
    input_args: tuple[str, ...] = (),
    preserve_alpha: bool = True,
    max_edge: int = WX_STICKER_SIZE,
    video_attempts: bool = False,
    fast_bytes: int | None = None,
    path: str | Path | None = None,
) -> bytes:
    gifsicle = find_gifsicle()
    attempts = _gif_attempts(0.0, max_edge, video=video_attempts)
    base_fps = attempts[0][1]
    base_edge = attempts[0][0]
    src_frames, orig_w, orig_h = _decode_video_rgba_frames(
        data, ffmpeg, ext=ext, input_args=input_args,
        preserve_alpha=preserve_alpha, max_edge=base_edge, base_fps=base_fps,
        path=path,
    )
    duration = max(0.05, len(src_frames) / base_fps)
    if not video_attempts:
        attempts = _gif_attempts(duration, max_edge, video=False)
    return _encode_rgba_attempts_to_gif(
        attempts,
        duration,
        base_fps,
        lambda edge: _fit_size(orig_w, orig_h, edge),
        lambda n_out: [min(len(src_frames) - 1, int(i * len(src_frames) / n_out)) for i in range(n_out)],
        lambda idx, w, h: src_frames[idx] if (w, h) == (orig_w, orig_h) else _resize_rgba(src_frames[idx], w, h),
        ffmpeg,
        gifsicle,
        fast_bytes=fast_bytes,
        max_diff_thresh=8,
        rms_thresh=1.2,
        precleaned_size=(orig_w, orig_h),
    )


def _is_webm(data: bytes, mime: str = "") -> bool:
    if mime == "video/webm":
        return True
    return len(data) >= 32 and data[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in data[:64].lower()


def _webm_decoder_args(data: bytes) -> tuple[str, ...]:
    """Select libvpx decoder for VP8/VP9 WebM so Matroska BlockAdditions alpha is preserved."""
    head = data[:4096]
    if b"V_VP8" in head:
        return ("-c:v", "libvpx")
    if b"V_AV1" in head:
        return ()
    return ("-c:v", "libvpx-vp9")


def _read_head_and_size(data: bytes, path: str | Path | None, limit: int = 4096) -> tuple[bytes, int]:
    if path is not None:
        p = Path(path)
        size = p.stat().st_size
        with open(p, "rb") as f:
            head = f.read(limit)
        return head, size
    return data[:limit], len(data)


def webm_to_wechat_gif(
    data: bytes,
    ffmpeg: str,
    *,
    max_edge: int = WX_STICKER_SIZE,
    fast_bytes: int | None = None,
    path: str | Path | None = None,
) -> bytes:
    head, _ = _read_head_and_size(data, path, 4096)
    dec_args = _webm_decoder_args(head)
    try:
        return _transcode_video_to_wechat_gif(
            data, ffmpeg, ext=".webm", input_args=dec_args, preserve_alpha=True,
            max_edge=max_edge, fast_bytes=fast_bytes, path=path,
        )
    except subprocess.CalledProcessError as e:
        err = (e.stderr or b"").decode(errors="replace").lower()
        if dec_args and ("unknown decoder" in err or ("decoder" in err and "not found" in err)):
            log.warning("ffmpeg lacks %s decoder; falling back to default WebM decoder (alpha may be lost)", dec_args[-1])
            return _transcode_video_to_wechat_gif(
                data, ffmpeg, ext=".webm", input_args=(), preserve_alpha=True,
                max_edge=max_edge, fast_bytes=fast_bytes, path=path,
            )
        raise


def gif_media_to_wechat_gif(
    data: bytes,
    mime: str,
    ffmpeg: str | None,
    *,
    max_edge: int = WX_STICKER_SIZE,
    static_max_edge: int = WX_STICKER_STATIC_SIZE,
    fast_bytes: int | None = None,
    path: str | Path | None = None,
) -> bytes:
    """Convert a Telegram GIF (MP4, WebM, or GIF) into a <=max_edge <=1MB WeChat sticker GIF."""
    eff_fast = default_fast_bytes(max_edge) if fast_bytes is None else fast_bytes
    head, data_len = _read_head_and_size(data, path, 4096)
    if mime == "image/gif" or head[:6] in (b"GIF87a", b"GIF89a"):
        _ensure_pil()
        src = path if path is not None else io.BytesIO(data)
        with Image.open(src) as im:
            n_frames = getattr(im, "n_frames", 1)
            if n_frames <= 1:
                raw_data = Path(path).read_bytes() if path is not None else data
                return webp_to_wechat_gif(
                    raw_data, ffmpeg, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes,
                )
            compliant = False
            if (
                data_len <= WX_STICKER_MAX_BYTES
                and max(im.size) <= max_edge
                and n_frames <= WX_STICKER_MAX_FRAMES
            ):
                max_ms = int(WX_STICKER_MAX_SECONDS * 1000)
                total_ms = 0
                for f in ImageSequence.Iterator(im):
                    total_ms += max(20, int(f.info.get("duration") or 50))
                    if total_ms > max_ms:
                        break
                compliant = total_ms <= max_ms
        if compliant and data_len <= eff_fast:
            return Path(path).read_bytes() if path is not None else data
        if ffmpeg:
            out = _transcode_video_to_wechat_gif(
                data, ffmpeg, ext=".gif", preserve_alpha=True, max_edge=max_edge, fast_bytes=fast_bytes, path=path,
            )
        else:
            raw_data = Path(path).read_bytes() if path is not None else data
            out = webp_to_wechat_gif(
                raw_data, None, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes,
            )
        if compliant:
            orig = Path(path).read_bytes() if path is not None else data
            if len(orig) <= len(out):
                return orig
        return out
    if not ffmpeg:
        raise ValueError("ffmpeg_missing")
    if _is_webm(head, mime):
        return webm_to_wechat_gif(data, ffmpeg, max_edge=max_edge, fast_bytes=fast_bytes, path=path)
    return _transcode_video_to_wechat_gif(
        data, ffmpeg, ext=".mp4", preserve_alpha=False, max_edge=max_edge, video_attempts=True,
        fast_bytes=fast_bytes, path=path,
    )


class StickerDiskCache:
    """Bounded on-disk LRU cache mapping Telegram media digests to converted WeChat stickers (PNG/GIF)."""

    def __init__(self, root: str | os.PathLike[str], max_bytes: int = STICKER_CACHE_MAX_BYTES):
        self.root = Path(root)
        self.max_bytes = max(0, max_bytes)

    def _path_for(self, key: str) -> Path:
        digest = hashlib.sha256(f"v{STICKER_CACHE_VERSION}:{key}".encode("utf-8")).hexdigest()[:32]
        return self.root / f"v{STICKER_CACHE_VERSION}_{digest}.bin"

    def get(self, key: str) -> bytes | None:
        if self.max_bytes <= 0:
            return None
        path = self._path_for(key)
        try:
            st = path.stat()
            if not (0 < st.st_size <= WX_STICKER_MAX_BYTES):
                return None
            data = path.read_bytes()
            os.utime(path, None)
            return data
        except OSError:
            return None

    def put(self, key: str, data: bytes) -> None:
        if self.max_bytes <= 0 or not (0 < len(data) <= WX_STICKER_MAX_BYTES):
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            dst = self._path_for(key)
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".bin", dir=self.root)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.replace(tmp_name, dst)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            self._prune()
        except OSError as e:
            log.debug("Sticker disk cache write failed: %s", e)

    def _prune(self) -> None:
        try:
            entries: list[tuple[int, int, Path]] = []
            total = 0
            orphan_cutoff_ns = time.time_ns() - 3600 * 1_000_000_000
            for p in self.root.iterdir():
                if not p.is_file():
                    continue
                if p.name.startswith(".tmp-") and p.suffix == ".bin":
                    try:
                        if p.stat().st_mtime_ns < orphan_cutoff_ns:
                            p.unlink()
                    except OSError:
                        pass
                    continue
                if p.suffix not in (".bin", ".gif", ".png"):
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                total += st.st_size
                entries.append((st.st_mtime_ns, st.st_size, p))
            if total <= self.max_bytes:
                return
            entries.sort(key=lambda item: item[0])
            for _, size, p in entries:
                if total <= self.max_bytes:
                    break
                try:
                    p.unlink()
                    total -= size
                except OSError:
                    pass
        except OSError:
            pass


def _sha256_file_meta(path: str | Path, *, need_hash: bool = True) -> tuple[str, int, bytes]:
    """Read header, size, and optionally streaming SHA-256 of a file in 64 KiB chunks."""
    p = Path(path)
    if not need_hash:
        size = p.stat().st_size
        with open(p, "rb") as f:
            head = f.read(4096)
        return "", size, head
    h = hashlib.sha256()
    size = 0
    head = b""
    with open(p, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            if len(head) < 4096:
                head += chunk[:4096 - len(head)]
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size, head


def _inspect_sticker_output(out: bytes) -> tuple[str, int, int, int] | None:
    try:
        _ensure_pil()
        with Image.open(io.BytesIO(out)) as gim:
            fmt = (gim.format or ("PNG" if out.startswith(PNG_MAGIC) else "GIF")).upper()
            return fmt, gim.size[0], gim.size[1], getattr(gim, "n_frames", 1)
    except Exception:
        return None


def _resolve_key_and_cache(
    cache: StickerDiskCache | None,
    cache_key: str | None,
    key_prefix: str,
    data: bytes,
) -> tuple[str, bytes | None]:
    key = cache_key or f"{key_prefix}{hashlib.sha256(data).hexdigest()}"
    cached = cache.get(key) if cache is not None else None
    return key, cached


async def _run_wechat_sticker_convert(
    label: str,
    mime: str,
    data: bytes,
    fn: Callable[[], bytes],
    *,
    cache: StickerDiskCache | None = None,
    cache_key: str | None = None,
    key_prefix: str | None = None,
    input_size: int | None = None,
) -> tuple[str, bytes] | str:
    prefix = f"{label}:{mime}:" if key_prefix is None else key_prefix
    if cache is not None or cache_key is None:
        key, cached = await asyncio.to_thread(_resolve_key_and_cache, cache, cache_key, prefix, data)
        if cached is not None:
            log.debug("Sticker cache hit for %s %s (%d B)", mime, label, len(cached))
            return "sticker", cached
    else:
        key = cache_key
    t0 = time.monotonic()
    eff_in_size = len(data) if input_size is None else input_size

    def _work() -> tuple[bytes, tuple[str, int, int, int] | None]:
        try:
            out = fn()
            if cache is not None:
                cache.put(key, out)
            return out, _inspect_sticker_output(out)
        finally:
            maybe_trim_memory()

    try:
        out, meta = await run_in_media_executor(_work)
        if meta is not None:
            fmt, w, h, n_frames = meta
            if fmt == "PNG":
                log.info("Converted %s %s (%d B) -> %dx%d PNG (%d B) in %.2fs",
                         mime, label, eff_in_size, w, h, len(out), time.monotonic() - t0)
            else:
                log.info("Converted %s %s (%d B) -> %dx%d %s (%d frames, %d B) in %.2fs",
                         mime, label, eff_in_size, w, h, fmt, n_frames, len(out), time.monotonic() - t0)
        return "sticker", out
    except Exception as e:
        log.warning("WeChat %s conversion failed (%s): %s", label, mime, e)
        return f"贴纸转换失败：{type(e).__name__}"


async def to_wechat_sticker(
    data: bytes,
    mime: str,
    *,
    cache: StickerDiskCache | None = None,
    cache_key: str | None = None,
    max_edge: int = WX_STICKER_SIZE,
    static_max_edge: int = WX_STICKER_STATIC_SIZE,
    fast_bytes: int | None = None,
) -> tuple[str, bytes] | str:
    """Convert a Telegram sticker (.webp / .tgs / .webm) to a PNG (static) or transparent GIF (animated) for WeChat."""
    ffmpeg = find_ffmpeg()
    eff_fast = default_fast_bytes(max_edge) if fast_bytes is None else fast_bytes
    key_prefix = f"sticker:{mime}:{max_edge}:{static_max_edge}:{eff_fast}:"
    if mime == "image/webp":
        return await _run_wechat_sticker_convert(
            "sticker", mime, data,
            lambda: webp_to_wechat_gif(
                data, ffmpeg, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes,
            ),
            cache=cache, cache_key=cache_key, key_prefix=key_prefix,
        )
    if mime == "application/x-tgsticker":
        return await _run_wechat_sticker_convert(
            "sticker", mime, data,
            lambda: tgs_to_wechat_gif(
                data, ffmpeg, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes,
            ),
            cache=cache, cache_key=cache_key, key_prefix=key_prefix,
        )
    if _is_webm(data, mime):
        if not ffmpeg:
            return "需要 ffmpeg 才能转换视频贴纸"
        return await _run_wechat_sticker_convert(
            "sticker", "video/webm", data,
            lambda: webm_to_wechat_gif(data, ffmpeg, max_edge=max_edge, fast_bytes=fast_bytes),
            cache=cache, cache_key=cache_key, key_prefix=key_prefix,
        )
    return f"不支持的贴纸格式 {mime}"


async def gif_to_wechat_sticker(
    data: bytes = b"",
    mime: str = "video/mp4",
    *,
    cache: StickerDiskCache | None = None,
    cache_key: str | None = None,
    max_edge: int = WX_STICKER_SIZE,
    static_max_edge: int = WX_STICKER_STATIC_SIZE,
    fast_bytes: int | None = None,
    path: str | Path | None = None,
) -> tuple[str, bytes] | str:
    """Convert a Telegram GIF (MP4/GIF/WebM) to a WeChat sticker GIF (supports zero-copy disk `path`)."""
    ffmpeg = find_ffmpeg()
    eff_fast = default_fast_bytes(max_edge) if fast_bytes is None else fast_bytes
    key_prefix = f"GIF:{mime}:{max_edge}:{static_max_edge}:{eff_fast}:"
    if path is not None:
        try:
            digest, input_size, head = await asyncio.to_thread(_sha256_file_meta, path, need_hash=(cache_key is None))
        except OSError as e:
            log.warning("WeChat GIF conversion failed (%s): %s", mime, e)
            return f"贴纸转换失败：{type(e).__name__}"
        is_gif_bytes = mime == "image/gif" or head[:6] in (b"GIF87a", b"GIF89a")
        if not is_gif_bytes and not ffmpeg:
            return "需要 ffmpeg 才能转换动态表情"
        eff_key = cache_key or f"{key_prefix}{digest}"
        return await _run_wechat_sticker_convert(
            "GIF", mime, b"",
            lambda: gif_media_to_wechat_gif(
                b"", mime, ffmpeg, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes, path=path,
            ),
            cache=cache, cache_key=eff_key, input_size=input_size,
        )
    is_gif_bytes = mime == "image/gif" or data[:6] in (b"GIF87a", b"GIF89a")
    if not is_gif_bytes and not ffmpeg:
        return "需要 ffmpeg 才能转换动态表情"
    return await _run_wechat_sticker_convert(
        "GIF", mime, data,
        lambda: gif_media_to_wechat_gif(
            data, mime, ffmpeg, max_edge=max_edge, static_max_edge=static_max_edge, fast_bytes=fast_bytes,
        ),
        cache=cache, cache_key=cache_key, key_prefix=key_prefix,
    )


def wechat_image_to_tg_webp(im: Image.Image) -> tuple[bytes, int, int]:
    rgba = im.convert("RGBA")
    w, h = _fit_size(rgba.size[0], rgba.size[1], TG_STICKER_SIZE, upscale=True)
    if (w, h) != rgba.size:
        rgba = _resize_rgba(rgba, w, h)
    out = io.BytesIO()
    rgba.save(out, "WEBP", quality=92, method=6)
    return out.getvalue(), w, h


def wechat_gif_to_tg_webm(data: bytes, ffmpeg: str) -> tuple[bytes, int, int, float] | None:
    _ensure_pil()
    with Image.open(io.BytesIO(data)) as im:
        n_frames = getattr(im, "n_frames", 1)
        if n_frames <= 1:
            return None
        total_ms = 0
        for frame in ImageSequence.Iterator(im):
            total_ms += max(20, int(frame.info.get("duration") or 100))
        im_w, im_h = im.size
    dur_s = max(0.1, total_ms / 1000.0)
    out_dur = min(TG_VIDEO_STICKER_MAX_SECONDS, dur_s)
    target_fps = min(TG_VIDEO_STICKER_MAX_FPS, max(1, round(n_frames / dur_s)))
    out_w, out_h = _fit_size(im_w, im_h, TG_STICKER_SIZE, even=True, upscale=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.gif")
        with open(src, "wb") as f:
            f.write(data)
        vf = f"fps={target_fps},scale={out_w}:{out_h}:flags=lanczos,format=yuva420p"
        out = _encode_tg_webm(ffmpeg, ["-i", src], ["-vf", vf], os.path.join(tmp, "out.webm"))
    return (out, out_w, out_h, out_dur) if out is not None else None


def _encode_tg_webm(ffmpeg: str, input_args: list[str], filter_args: list[str], out_path: str) -> bytes | None:
    """Encode to a <= 3 s VP9 webm (alpha kept), lowering quality until it fits Telegram's 256 KB cap."""
    for crf, bitrate in ((20, "650k"), (26, "450k"), (34, "280k"), (42, "150k")):
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               *input_args, "-t", f"{TG_VIDEO_STICKER_MAX_SECONDS:g}", *filter_args,
               "-c:v", "libvpx-vp9", "-b:v", bitrate, "-crf", str(crf),
               "-deadline", "good", "-cpu-used", "2",
               "-auto-alt-ref", "0", "-an", out_path]
        res = subprocess.run(cmd, capture_output=True, timeout=120)
        if res.returncode != 0:
            log.info("Telegram video sticker encode failed: %s", res.stderr.decode(errors="replace").strip()[-300:])
            return None
        with open(out_path, "rb") as f:
            out = f.read()
        if len(out) <= TG_VIDEO_STICKER_MAX_BYTES:
            return out
    return None


def set_default_reverse_sticker_cache(cache: StickerDiskCache | None) -> None:
    """Configure an optional module-level disk cache for `from_wechat_sticker`."""
    global _DEFAULT_REVERSE_CACHE
    _DEFAULT_REVERSE_CACHE = cache


def _pack_reverse_sticker(kind: str, payload: bytes, meta: dict) -> bytes:
    header = json.dumps({"kind": kind, "meta": meta}, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return _REVERSE_CACHE_MAGIC + header + b"\n" + payload


def _unpack_reverse_sticker(blob: bytes) -> tuple[str, bytes, dict] | None:
    if not blob.startswith(_REVERSE_CACHE_MAGIC):
        return None
    nl = blob.find(b"\n", len(_REVERSE_CACHE_MAGIC))
    if nl <= len(_REVERSE_CACHE_MAGIC):
        return None
    try:
        obj = json.loads(blob[len(_REVERSE_CACHE_MAGIC):nl].decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("kind")
    meta = obj.get("meta")
    payload = blob[nl + 1:]
    if kind in ("static", "video") and isinstance(meta, dict) and payload:
        return kind, payload, meta
    return None


def from_wechat_sticker(
    data: bytes,
    mime: str,
    *,
    cache: StickerDiskCache | None = None,
) -> tuple[str, bytes, dict] | None:
    """Convert a downloaded WeChat sticker to a Telegram static (.webp) or video (.webm) sticker.

    Returns ("static", bytes, {"w", "h"}) or ("video", bytes, {"w", "h", "duration"}) or None.
    """
    eff_cache = cache if cache is not None else _DEFAULT_REVERSE_CACHE
    cache_key = ""
    if eff_cache is not None and data:
        cache_key = f"from_wx:{mime}:{hashlib.sha256(data).hexdigest()}"
        if cached_blob := eff_cache.get(cache_key):
            if unpacked := _unpack_reverse_sticker(cached_blob):
                log.debug("Reverse sticker cache hit for %s (%d B)", mime, len(unpacked[1]))
                return unpacked

    ffmpeg = find_ffmpeg()
    result: tuple[str, bytes, dict] | None = None
    try:
        if mime == "image/x-wxgf":
            if not ffmpeg:
                return None
            try:
                result = wxgf_to_tg_sticker(data, ffmpeg)
            except WxgfUnsupportedError:
                log.info("Unsupported wxgf sticker layout (grid-tiled or VVC)")
                return None
            except Exception as e:
                log.info("Could not decode wxgf sticker animation (%s); sending its first frame", e)
                webp, w, h = wechat_image_to_tg_webp(wxgf_to_image(data, ffmpeg))
                result = ("static", webp, {"w": w, "h": h})
        elif mime == "image/gif":
            _ensure_pil()
            with Image.open(io.BytesIO(data)) as im:
                n_frames = getattr(im, "n_frames", 1)
                if n_frames <= 1:
                    im.load()
                    webp, w, h = wechat_image_to_tg_webp(im)
                    result = ("static", webp, {"w": w, "h": h})
            if result is None:
                if not ffmpeg:
                    return None
                res = wechat_gif_to_tg_webm(data, ffmpeg)
                if not res:
                    return None
                webm, w, h, dur = res
                result = ("video", webm, {"w": w, "h": h, "duration": dur})
        elif mime in ("image/png", "image/jpeg", "image/webp"):
            _ensure_pil()
            with Image.open(io.BytesIO(data)) as im:
                im.load()
                webp, w, h = wechat_image_to_tg_webp(im)
            result = ("static", webp, {"w": w, "h": h})
    except Exception as e:
        log.info("Could not convert WeChat sticker (%s) to Telegram sticker: %s", mime, e)
        return None

    if result is not None and eff_cache is not None and cache_key:
        eff_cache.put(cache_key, _pack_reverse_sticker(result[0], result[1], result[2]))
    return result


_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def extract_video_meta_and_thumb(data: bytes, filename: str = "video.mp4", *,
                                 path: str | None = None) -> tuple[int, int, float, bytes] | None:
    """Extract display (width, height, duration_s, jpeg_thumb_bytes) from a video using ffmpeg.

    Reads the video from `path` when given (large downloads stay on disk), else from `data`.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg or not (data or path):
        return None
    ext = os.path.splitext(filename)[1].lower() if "." in filename else ".mp4"
    if not ext or not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        ext = ".mp4"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            frame = os.path.join(tmp, "frame.jpg")
            if path:
                src = path
            else:
                src = os.path.join(tmp, f"in{ext}")
                with open(src, "wb") as f:
                    f.write(data)
            res = subprocess.run(
                [ffmpeg, "-hide_banner", "-y", "-i", src, "-frames:v", "1", "-q:v", "3", frame],
                capture_output=True, text=True, errors="replace", timeout=30,
            )
            if res.returncode != 0 or not os.path.exists(frame):
                return None
            _ensure_pil()
            with Image.open(frame) as im:
                im.load()
                w, h = im.size
                thumb_im = im.convert("RGB")
                thumb_im.thumbnail((320, 320), Image.LANCZOS)
                buf = io.BytesIO()
                thumb_im.save(buf, "JPEG", quality=85)
                thumb_bytes = buf.getvalue()
        m = _FFMPEG_DURATION_RE.search(res.stderr or "")
        duration = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 0.0
        return w, h, duration, thumb_bytes
    except Exception as e:
        log.info("Could not extract video metadata/thumbnail: %s", e)
        return None


def prepare_video_cover_and_thumb(data: bytes) -> tuple[int, int, bytes, bytes] | None:
    """Convert an official cover image (JPEG/PNG/WebP/wxgf) into Telegram-ready `(w, h, thumb_jpg, cover_jpg)`.

    `thumb_jpg` fits within 320x320 and <= 200 KiB for universal Telegram thumbnail display;
    `cover_jpg` fits within 1280x1280 for HD video covers (Bot API `cover` / MTProto `video_cover`).
    """
    if not data:
        return None
    try:
        _ensure_pil()
        if data.startswith(b"wxgf"):
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                return None
            im = wxgf_to_image(data, ffmpeg)
            rgb = on_white(im)
        else:
            with Image.open(io.BytesIO(data)) as im:
                im.load()
                rgb = on_white(im)
        orig_w, orig_h = rgb.size
        if orig_w <= 0 or orig_h <= 0:
            return None

        thumb_im = rgb.copy()
        thumb_im.thumbnail((320, 320), Image.LANCZOS)
        thumb_bytes = b""
        for quality in (85, 70, 55):
            tbuf = io.BytesIO()
            thumb_im.save(tbuf, "JPEG", quality=quality)
            thumb_bytes = tbuf.getvalue()
            if len(thumb_bytes) <= 190 * 1024:
                break

        cover_im = rgb.copy()
        cover_im.thumbnail((1280, 1280), Image.LANCZOS)
        cbuf = io.BytesIO()
        cover_im.save(cbuf, "JPEG", quality=88)
        cover_bytes = cbuf.getvalue()
        return orig_w, orig_h, thumb_bytes, cover_bytes
    except Exception as e:
        log.info("Could not prepare official video cover/thumbnail: %s", e)
        return None
