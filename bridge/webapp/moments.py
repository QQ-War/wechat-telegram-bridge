"""WeChat Moments Mini App viewer, feed/album enrichment, posting, deletion, and Range media proxy."""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import io
import ipaddress
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx
from aiohttp import web

from .. import article as _article
from .. import stickers
from ..contacts import _CARD_SYSTEM_IDS
from ..emojis import replace_wx_emojis
from ..formatting import MEDIA_REASONS, _is_official_account, _is_openim
from ..moments import MOMENT_ERRORS
from ..moments import _format_location as _format_moment_location
from ..moments import _moment_api_error
from ..moments import _share_meta as _moment_share_meta
from ..wechat import OP_OK, Media, WeChatError, is_group_id
from .auth import (
    MOMENTS_PREFIX,
    make_moments_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    verify_handoff_ticket,
    verify_init_data,
    verify_moments_sig,
)
from .media import (
    _parse_single_range,
    _sniff_upload_image_mime,
    _sniff_web_image_mime,
    cached_binary_response,
    parse_cover_offset,
    read_bounded_upload,
)

log = logging.getLogger(__name__)

_MOMENT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_MOMENT_ID_RE = re.compile(r"^[0-9]{1,32}$")
_MOMENT_AUTHOR_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,56}$")
_MOMENT_POST_TEXT_MAX_BYTES = 64 * 1024
_MOMENTS_JSON_MAX_BYTES = 256 * 1024
_MOMENT_POST_MAX_PHOTOS = 9
_MOMENT_POST_MAX_MENTIONS = 10
_MOMENT_POST_MAX_AUDIENCE = 5000
_MOMENT_UPLOAD_IMG_MAX = 25 * 1024 * 1024
_MOMENT_UPLOAD_VID_MAX = 80 * 1024 * 1024
_MOMENT_UPLOAD_MEM_MAX = 4 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_MAX_ITEMS = 160
_MOMENTS_MEDIA_CACHE_MAX_BYTES = 16 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES = 10 * 1024 * 1024
_MOMENTS_VIDEO_THUMB_FALLBACK_MAX_BYTES = 16 * 1024 * 1024
_MOMENTS_STREAM_CHUNK_BYTES = 64 * 1024
_MOMENTS_MEDIA_KINDS_MAX = 2000
_MOMENTS_MEDIA_CACHE_TTL = 1800.0
_MOMENTS_TICKET_BUCKET_SECS = 600
_MOMENTS_TICKET_MIN_REMAIN = 600.0
_MOMENTS_PREWARM_POSTS = 6
_MOMENTS_PREWARM_THUMBS_MAX = 18
_MOMENTS_PREWARM_FULL_MAX = 2
_MOMENT_SHARE_DRAFT_TTL = 7200.0
_MOMENT_SHARE_DRAFT_IDLE_TTL = 1800.0
_MOMENT_SHARE_DRAFT_MAX = 200
_MOMENT_SHARE_DRAFT_MAX_BYTES = 12 * 1024 * 1024
_MOMENT_SHARE_URL_MAX = 4096
_MOMENT_SHARE_TITLE_MAX = 512
_MOMENT_SHARE_HTML_MAX_BYTES = 512 * 1024
_MOMENT_SHARE_COVER_MAX_BYTES = 8 * 1024 * 1024
_MOMENT_PROFILE_COVER_MAX_BYTES = 10 * 1024 * 1024
_MOMENTS_COVER_CACHE_TTL = 3600.0
_MOMENT_SHARE_FETCH_TIMEOUT = 8.0
_MOMENT_SHARE_MAX_REDIRECTS = 3
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_OA_NICKNAME_RE = re.compile(r'var\s+nickname\s*=\s*htmlDecode\(\s*"([^"]+)"\s*\)')
_OA_MSG_TITLE_RE = re.compile(r'var\s+msg_title\s*=\s*[\'"]([^\'"]+)[\'"]\.html\(false\)')
_OA_MSG_CDN_RE = re.compile(r'var\s+msg_cdn_url\s*=\s*"(https?://[^"]+)"')


def _safe_http_url(raw: object) -> str:
    s = str(raw or "").strip()
    if not s or len(s) > _MOMENT_SHARE_URL_MAX:
        return ""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    parts = urlsplit(s)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return s


def _is_oa_article_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "mp.weixin.qq.com" or host.endswith(".mp.weixin.qq.com")


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return False
    return bool(ip_obj.is_global)


async def _resolve_public_url(url: str, *, via_proxy: bool = False) -> tuple[str, str, str]:
    """Validate public HTTP(S) URL and return `(clean_url, error, pinned_ip)`.

    Rejects private/loopback/local hosts and any domain that resolves locally to a non-public IP,
    even when `via_proxy=True`.
    """
    clean = _safe_http_url(url)
    if not clean:
        return "", "请输入有效的 http:// 或 https:// 网址", ""
    parts = urlsplit(clean)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(
        (".localhost", ".local", ".localdomain", ".internal", ".lan", ".home"),
    ):
        return "", "不支持访问本地或内网地址", ""
    try:
        lit_ip = ipaddress.ip_address(host)
    except ValueError:
        lit_ip = None
    if lit_ip is not None:
        if not _is_public_ip(lit_ip):
            return "", "不支持访问本地或内网地址", ""
        return clean, "", str(lit_ip)
    if "." not in host:
        return "", "请输入完整的公网域名链接", ""
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    if not infos:
        if via_proxy:
            return clean, "", ""
        return "", "无法解析该链接的域名", ""
    pinned_v4 = ""
    pinned_v6 = ""
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            return "", "链接域名解析地址无效", ""
        if not _is_public_ip(ip_obj):
            return "", "不支持访问本地或内网地址", ""
        if isinstance(ip_obj, ipaddress.IPv4Address) and not pinned_v4:
            pinned_v4 = str(ip_obj)
        elif isinstance(ip_obj, ipaddress.IPv6Address) and not pinned_v6:
            pinned_v6 = str(ip_obj)
    return clean, "", (pinned_v4 or pinned_v6)


async def _validate_public_url(url: str, *, via_proxy: bool = False) -> tuple[str, str]:
    """Validate that `url` is a public HTTP(S) URL and reject private/loopback/local hosts (SSRF guard)."""
    clean, err, _ = await _resolve_public_url(url, via_proxy=via_proxy)
    return clean, err


def _pin_url_to_ip(url: str, pinned_ip: str) -> tuple[str, str, str]:
    """Rewrite URL netloc to `pinned_ip` for DNS-rebinding-safe connect; return `(req_url, host_hdr, orig_host)`."""
    parts = urlsplit(url)
    orig_host = (parts.hostname or "").strip()
    if not orig_host or not pinned_ip:
        return url, orig_host, orig_host
    port = parts.port
    default_port = 443 if parts.scheme.lower() == "https" else 80
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{port}" if (port is not None and port != default_port) else ip_host
    host_hdr = f"{orig_host}:{port}" if (port is not None and port != default_port) else orig_host
    pinned_url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
    return pinned_url, host_hdr, orig_host


def _verify_public_peer_ip(resp: httpx.Response) -> None:
    """Reject responses whose actual connected TCP peer IP is non-public (defense against DNS rebinding)."""
    net_stream = resp.extensions.get("network_stream") if isinstance(resp.extensions, dict) else None
    if net_stream is None or not hasattr(net_stream, "get_extra_info"):
        return
    peer = net_stream.get_extra_info("peername") or net_stream.get_extra_info("server_addr")
    if isinstance(peer, tuple) and peer:
        peer_raw = str(peer[0]).split("%", 1)[0]
        try:
            peer_ip = ipaddress.ip_address(peer_raw)
        except ValueError:
            raise ValueError("链接域名解析地址无效") from None
        if not _is_public_ip(peer_ip):
            raise ValueError("不支持访问本地或内网地址")


class _LinkMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self._in_title = False
        self._title_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title" and not self._title_parts:
            self._in_title = True
            return
        if t != "meta":
            return
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        key = (amap.get("property") or amap.get("name") or "").lower()
        val = amap.get("content") or ""
        if key and val and key not in self.meta:
            self.meta[key] = val

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len(self._title_parts) < 16:
            self._title_parts.append(data)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split()).strip()


def _extract_html_link_meta(html_text: str, page_url: str) -> dict[str, str]:
    """Extract title, optional OA account name, and cover image URL from HTML metadata."""
    parser = _LinkMetaParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass

    meta = parser.meta
    title = (
        meta.get("og:title")
        or meta.get("twitter:title")
        or parser.title
        or ""
    )
    if not title and (m := _OA_MSG_TITLE_RE.search(html_text)):
        title = _html.unescape(m.group(1))
    title = " ".join(title.split())[:_MOMENT_SHARE_TITLE_MAX].strip()

    account_name = ""
    if _is_oa_article_url(page_url):
        if m := _OA_NICKNAME_RE.search(html_text):
            account_name = _html.unescape(m.group(1)).strip()
        if not account_name:
            site_name = (meta.get("og:site_name") or "").strip()
            if site_name and site_name != "微信公众平台":
                account_name = site_name
        if not account_name:
            account_name = (meta.get("author") or "").strip()
    account_name = " ".join(account_name.split())[:120].strip()

    raw_cover = meta.get("og:image") or meta.get("twitter:image") or ""
    if not raw_cover and (m := _OA_MSG_CDN_RE.search(html_text)):
        raw_cover = _html.unescape(m.group(1))
    cover_url = _safe_http_url(urljoin(page_url, raw_cover)) if raw_cover else ""
    return {"title": title, "accountName": account_name, "coverUrl": cover_url}


async def _fetch_public_bytes(
    url: str,
    *,
    proxy: str = "",
    max_bytes: int,
    referer: str = "",
    accept: str = "text/html,application/xhtml+xml,*/*;q=0.8",
) -> tuple[bytes, str, str]:
    """Fetch a public HTTP(S) resource with per-hop SSRF validation, IP pinning, and bounded body read."""
    via_proxy = bool(proxy)
    cur_url, err, pinned_ip = await _resolve_public_url(url, via_proxy=via_proxy)
    if err:
        raise ValueError(err)

    base_headers = {"User-Agent": _article.USER_AGENT, "Accept": accept}
    if referer:
        base_headers["Referer"] = referer

    timeout = httpx.Timeout(_MOMENT_SHARE_FETCH_TIMEOUT, connect=5.0)
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        proxy=proxy or None,
        trust_env=False,
    ) as client:
        for _ in range(_MOMENT_SHARE_MAX_REDIRECTS + 1):
            req_url = cur_url
            req_headers = dict(base_headers)
            req_extensions: dict[str, Any] | None = None
            if not via_proxy and pinned_ip:
                req_url, host_hdr, orig_host = _pin_url_to_ip(cur_url, pinned_ip)
                if host_hdr:
                    req_headers["Host"] = host_hdr
                if orig_host and urlsplit(cur_url).scheme.lower() == "https":
                    req_extensions = {"sni_hostname": orig_host}
            async with client.stream("GET", req_url, headers=req_headers, extensions=req_extensions) as resp:
                if not via_proxy:
                    _verify_public_peer_ip(resp)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        raise ValueError("网页重定向无效")
                    nxt = urljoin(cur_url, loc)
                    cur_url, err, pinned_ip = await _resolve_public_url(nxt, via_proxy=via_proxy)
                    if err:
                        raise ValueError(err)
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    remain = max_bytes - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
                    if len(buf) >= max_bytes:
                        break
                return bytes(buf), ct, cur_url
    raise RuntimeError("重定向次数过多")


def _is_ordinary_wx_user(uid: str) -> bool:
    if not uid or len(uid) > 128:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uid):
        return False
    if is_group_id(uid) or _is_openim(uid) or _is_official_account(uid) or uid in _CARD_SYSTEM_IDS:
        return False
    return True


def _has_disallowed_control_chars(text: str) -> bool:
    return any((ord(c) < 32 or ord(c) == 127) and c not in ("\n", "\t") for c in text)


def _prepare_moment_image_upload(raw_or_path: bytes | Path, filename: str, mime: str) -> tuple[bytes, str, str] | None:
    """Pass JPEG/PNG/BMP through unchanged; transcode other image formats (e.g. WebP/GIF) to JPEG."""
    try:
        raw = raw_or_path.read_bytes() if isinstance(raw_or_path, Path) else raw_or_path
    except OSError:
        return None
    stem = Path(filename or "photo").stem[:60] or "photo"
    if raw[:3] == b"\xff\xd8\xff":
        return raw, f"{stem}.jpg", "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, f"{stem}.png", "image/png"
    if raw[:2] == b"BM":
        return raw, f"{stem}.bmp", "image/bmp"
    try:
        from PIL import Image, ImageOps
        from ..mem import configure_pil_plugins

        configure_pil_plugins()

        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            buf = io.BytesIO()
            stickers.on_white(im).save(buf, "JPEG", quality=92)
            return buf.getvalue(), f"{stem}.jpg", "image/jpeg"
    except Exception:
        return None


def _check_moment_video_upload(head: bytes, filename: str, mime: str) -> tuple[str, str] | None:
    """Validate MP4 / MOV / 3GP container signature (`ftyp` box) and return `(mime, ext)`."""
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None
    brand = head[8:12].lower()
    ext = Path(filename or "").suffix.lower()
    m_l = (mime or "").split(";")[0].strip().lower()
    if brand == b"qt  " or ext == ".mov" or m_l == "video/quicktime":
        return "video/quicktime", ".mov"
    if brand.startswith((b"3gp", b"3g2")) or ext == ".3gp" or m_l == "video/3gpp":
        return "video/3gpp", ".3gp"
    return "video/mp4", ".mp4"


def _moment_op_error(op: dict, *, kind: str = "comment") -> str:
    state = str(op.get("state") or "unknown")
    if state == "needs_review":
        if kind == "post":
            return "动态已提交但结果未知，为避免重复发送不会自动重试，请刷新朋友圈确认"
        return MOMENT_ERRORS["needs_review"]
    if state == "expired":
        return "操作已过期，请刷新朋友圈确认后再试"
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    code = str(result.get("code") or op.get("reason") or err.get("code") or state)
    return MOMENT_ERRORS.get(code) or MEDIA_REASONS.get(code) or code


def _format_wx_moment_rel_time(ts: object, *, now: float | None = None) -> str:
    """WeChat Moments style timestamp: `刚刚` / `15分钟前` / `13小时前` / `7天前` / `2025年11月3日`."""
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0, int(cur - val))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60}分钟前"
    if diff < 86400:
        return f"{diff // 3600}小时前"
    if diff < 30 * 86400:
        return f"{diff // 86400}天前"
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    now_dt = datetime.fromtimestamp(cur, tz=timezone(timedelta(hours=8)))
    if dt.year == now_dt.year:
        return f"{dt.month}月{dt.day}日"
    return f"{dt.year}年{dt.month}月{dt.day}日"


class MomentsWebMixin:
    """WeChat Moments Mini App routes mixed into `WebApp`."""

    def moments_link(self, *, author: str = "", moment_id: str = "", signed: bool = False) -> str:
        """Mini App link (`?startapp=m_<eid>`) or signed HTTPS URL for WeChat Moments browsing."""
        mid_s = str(moment_id or "").strip()
        auth_s = str(author or "").strip()
        if mid_s and _MOMENT_ID_RE.fullmatch(mid_s):
            eid = f"p_{mid_s}"
        elif auth_s:
            if _MOMENT_AUTHOR_SAFE_RE.fullmatch(auth_s):
                eid = f"a_{auth_s}"
            else:
                eid = f"x_{secrets.token_hex(8)}"
                while len(self._moments_entries) >= 500:
                    self._moments_entries.popitem(last=False)
                self._moments_entries[eid] = (auth_s, "")
        else:
            eid = "feed"
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    @staticmethod
    def _share_draft_byte_size(draft: dict) -> int:
        cb = draft.get("coverBytes")
        cr = draft.get("coverRaw")
        return (len(cb) if isinstance(cb, (bytes, bytearray)) else 0) + (
            len(cr) if isinstance(cr, (bytes, bytearray)) else 0
        )

    def _evict_share_draft(self, did: str) -> None:
        item = self._moments_share_drafts.pop(did, None)
        if item is not None:
            task = item.pop("_coverTask", None)
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
            self._moments_share_draft_bytes = max(
                0, getattr(self, "_moments_share_draft_bytes", 0) - self._share_draft_byte_size(item),
            )

    def _prune_share_drafts(
        self, *, now: float | None = None, max_age: float = _MOMENT_SHARE_DRAFT_TTL,
    ) -> int:
        cur = time.monotonic() if now is None else now
        evicted = 0
        for did, item in list(self._moments_share_drafts.items()):
            if cur - float(item.get("createdAt") or 0) > max_age:
                self._evict_share_draft(did)
                evicted += 1
        total_bytes = sum(self._share_draft_byte_size(d) for d in self._moments_share_drafts.values())
        self._moments_share_draft_bytes = total_bytes
        while (
            len(self._moments_share_drafts) > _MOMENT_SHARE_DRAFT_MAX
            or self._moments_share_draft_bytes > _MOMENT_SHARE_DRAFT_MAX_BYTES
        ):
            oldest_did = next(iter(self._moments_share_drafts))
            self._evict_share_draft(oldest_did)
            evicted += 1
        return evicted

    def _get_share_draft(self, did: str) -> dict | None:
        if not did:
            return None
        draft = self._moments_share_drafts.get(did)
        if draft is None:
            return None
        if time.monotonic() - float(draft.get("createdAt") or 0) > _MOMENT_SHARE_DRAFT_TTL:
            self._evict_share_draft(did)
            return None
        self._moments_share_drafts.move_to_end(did)
        return draft

    async def _ensure_share_draft_cover_ready(self, draft: dict | None) -> None:
        if draft is None:
            return
        task = draft.get("_coverTask")
        if isinstance(task, asyncio.Task):
            try:
                await asyncio.shield(task)
            except Exception:
                pass

    def create_moments_share_draft(
        self,
        *,
        url: str,
        title: str = "",
        kind: str = "",
        account_name: str = "",
        cover_bytes: bytes | None = None,
        cover_mime: str = "",
        text: str = "",
        auto_resolve: bool = False,
    ) -> str:
        """Create an in-memory Moments rich-share draft (`link` or `article`) and return its draft ID."""
        self._prune_share_drafts()
        clean_url = _safe_http_url(url)
        share_kind = kind if kind in ("link", "article") else ("article" if _is_oa_article_url(clean_url) else "link")
        did = secrets.token_hex(8)
        raw_cover: bytes | None = None
        clean_mime = ""
        pending_cover: bytes | None = None
        if cover_bytes:
            if cover_bytes[:3] == b"\xff\xd8\xff":
                raw_cover, clean_mime = cover_bytes, "image/jpeg"
            elif cover_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                raw_cover, clean_mime = cover_bytes, "image/png"
            elif cover_bytes[:2] == b"BM":
                raw_cover, clean_mime = cover_bytes, "image/bmp"
            else:
                try:
                    asyncio.get_running_loop()
                    pending_cover = cover_bytes
                except RuntimeError:
                    prep = _prepare_moment_image_upload(cover_bytes, "cover.jpg", cover_mime or "image/jpeg")
                    if prep is not None:
                        raw_cover, _, clean_mime = prep
        draft: dict[str, Any] = {
            "id": did,
            "kind": share_kind,
            "url": clean_url,
            "title": str(title or "").strip()[:_MOMENT_SHARE_TITLE_MAX],
            "accountName": str(account_name or "").strip()[:120],
            "text": str(text or "").strip()[:2000],
            "coverBytes": raw_cover,
            "coverMime": clean_mime,
            "coverSourceId": "",
            "autoResolve": bool(auto_resolve),
            "createdAt": time.monotonic(),
        }
        if pending_cover is not None:
            draft["coverRaw"] = pending_cover

            async def _prep_cover(raw_in: bytes = pending_cover, mime_in: str = cover_mime or "image/jpeg") -> None:
                try:
                    prep = await stickers.run_in_media_executor(
                        _prepare_moment_image_upload, raw_in, "cover.jpg", mime_in,
                    )
                    if prep is not None:
                        out_bytes, _, out_mime = prep
                        draft["coverBytes"] = out_bytes
                        draft["coverMime"] = out_mime
                finally:
                    draft.pop("coverRaw", None)
                    draft.pop("_coverTask", None)
                    self._prune_share_drafts()

            task = asyncio.create_task(_prep_cover())
            draft["_coverTask"] = task
            self._tasks.add(task)
            task.add_done_callback(lambda t: self._tasks.discard(t))
        self._moments_share_drafts[did] = draft
        self._prune_share_drafts()
        return did

    def moments_share_link(self, draft_id: str) -> str:
        """Telegram Mini App URL (`?startapp=m_s_<did>`) or signed browser URL for a share draft."""
        eid = f"s_{draft_id}"
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    def moments_share_page_url(self, draft_id: str, *, back: bool = True, signed: bool = False) -> str:
        """In-place cross-Mini-App navigation path to open a Moments share draft composer."""
        eid = f"s_{draft_id}"
        suffix = "&back=1" if back else ""
        if not signed and self.app_name:
            return f"{self.prefix}/?tgWebAppStartParam={MOMENTS_PREFIX}{quote(eid)}{suffix}"
        sig = make_moments_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.prefix}/moments/{quote(eid)}?sig={sig}{suffix}"

    def _serialize_share_draft(self, draft: dict, eid: str, ticket: str) -> dict:
        cover_url = ""
        cover_did = ""
        if draft.get("coverBytes"):
            cover_did = str(draft["id"])
            cover_url = (
                f"{self.prefix}/moments/{quote(eid)}/draft-cover/{quote(cover_did, safe='')}"
                f"?ticket={quote(ticket, safe='')}"
            )
        return {
            "id": str(draft["id"]),
            "kind": str(draft.get("kind") or "link"),
            "url": str(draft.get("url") or ""),
            "title": str(draft.get("title") or ""),
            "accountName": str(draft.get("accountName") or ""),
            "text": str(draft.get("text") or ""),
            "coverDraftId": cover_did,
            "coverPreviewUrl": cover_url,
            "autoResolve": bool(draft.get("autoResolve")),
        }

    async def resolve_share_link(self, raw_url: str, *, eid: str = "", ticket: str = "") -> dict:
        """Fetch page title, OA account name, and optional cover thumbnail for a public HTTP(S) URL."""
        proxy = str(getattr(self.bridge.cfg.bridge, "article_proxy", "") or "").strip()
        clean_url, err = await _validate_public_url(raw_url, via_proxy=bool(proxy))
        if err:
            raise ValueError(err)

        final_url = clean_url
        title = ""
        account_name = ""
        cover_url = ""
        fetched = False
        warning = ""
        try:
            body, ct, final_url = await _fetch_public_bytes(
                clean_url, proxy=proxy, max_bytes=_MOMENT_SHARE_HTML_MAX_BYTES,
            )
            if not ct or "html" in ct or "xml" in ct or "text/" in ct:
                html_text = body.decode("utf-8", errors="replace")
                meta = _extract_html_link_meta(html_text, final_url)
                title = meta["title"]
                account_name = meta["accountName"]
                cover_url = meta["coverUrl"]
                fetched = True
        except ValueError:
            raise
        except Exception as e:
            log.debug("Could not fetch metadata for Moments share URL %s: %s", clean_url, e)
            warning = "未能自动读取网页标题，可手动填写后发表"

        kind = "article" if _is_oa_article_url(final_url) else "link"
        cover_bytes: bytes | None = None
        cover_mime = ""
        if cover_url:
            try:
                img_raw, img_ct, _ = await _fetch_public_bytes(
                    cover_url,
                    proxy=proxy,
                    max_bytes=_MOMENT_SHARE_COVER_MAX_BYTES,
                    referer=final_url,
                    accept="image/*,*/*;q=0.5",
                )
                if img_raw:
                    prep = await stickers.run_in_media_executor(
                        _prepare_moment_image_upload, img_raw, "cover.jpg", img_ct or "image/jpeg",
                    )
                    if prep is not None:
                        cover_bytes, _, cover_mime = prep
            except Exception as e:
                log.debug("Could not fetch cover image %s for Moments share: %s", cover_url, e)

        cover_did = ""
        cover_preview = ""
        if cover_bytes:
            cover_did = self.create_moments_share_draft(
                url=final_url,
                title=title,
                kind=kind,
                account_name=account_name,
                cover_bytes=cover_bytes,
                cover_mime=cover_mime,
            )
            if eid and ticket:
                cover_preview = (
                    f"{self.prefix}/moments/{quote(eid)}/draft-cover/{quote(cover_did, safe='')}"
                    f"?ticket={quote(ticket, safe='')}"
                )

        if not title:
            parts = urlsplit(final_url)
            title = parts.hostname or final_url
            if fetched and not warning:
                warning = "网页未提供标题，已默认填入域名，可自行修改"

        return {
            "kind": kind,
            "url": final_url,
            "title": title,
            "accountName": account_name,
            "coverDraftId": cover_did,
            "coverPreviewUrl": cover_preview,
            "fetched": fetched,
            "warning": warning,
        }

    def _resolve_moments_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _MOMENT_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "feed":
            return "", ""
        if eid.startswith("s_") and self._get_share_draft(eid[2:]) is not None:
            return "", ""
        if eid.startswith("p_") and _MOMENT_ID_RE.fullmatch(eid[2:]):
            return "", eid[2:]
        if eid.startswith("a_") and _MOMENT_AUTHOR_SAFE_RE.fullmatch(eid[2:]):
            return eid[2:], ""
        if eid in self._moments_entries:
            self._moments_entries.move_to_end(eid)
            return self._moments_entries[eid]
        return None

    def _moments_shell(self, eid: str, *, sig: str = "") -> web.Response:
        resolved = self._resolve_moments_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_author, init_mid = resolved if resolved is not None else ("", "")
        init_share_draft = eid[2:] if (safe_eid and safe_eid.startswith("s_")) else ""
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if safe_eid and not init_mid and (not init_author or (self_id and init_author == self_id)):
            self._prewarm_own_hero()
        return render_miniapp_shell(
            "moments.html",
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialAuthor": init_author,
                "initialMomentId": init_mid,
                "initialShareDraftId": init_share_draft,
            },
            allow_media=True,
        )

    async def _moments_page(self, request: web.Request) -> web.Response:
        return self._moments_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_moments(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_moments_entry(eid) is None:
            return "朋友圈链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以浏览朋友圈"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token)) and not (
                sig and verify_moments_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return ""
        if sig and verify_moments_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开朋友圈"

    def _note_moments_allowed(self, eid: str, uids: set[str], pids: set[str]) -> None:
        av = self._moments_allowed_avatars.get(eid)
        if av is None:
            while len(self._moments_allowed_avatars) >= 80:
                self._moments_allowed_avatars.popitem(last=False)
            av = set()
            self._moments_allowed_avatars[eid] = av
        else:
            self._moments_allowed_avatars.move_to_end(eid)
        av.update(u for u in uids if u)
        if len(av) > 2000:
            self._moments_allowed_avatars[eid] = set(list(av)[-1000:])

        ps = self._moments_allowed_posts.get(eid)
        if ps is None:
            while len(self._moments_allowed_posts) >= 80:
                self._moments_allowed_posts.popitem(last=False)
            ps = set()
            self._moments_allowed_posts[eid] = ps
        else:
            self._moments_allowed_posts.move_to_end(eid)
        ps.update(p for p in pids if p)
        if len(ps) > 2000:
            self._moments_allowed_posts[eid] = set(list(ps)[-1000:])

    def _note_moments_upload(self, eid: str, source_id: str) -> None:
        ups = self._moments_allowed_uploads.get(eid)
        if ups is None:
            while len(self._moments_allowed_uploads) >= 80:
                self._moments_allowed_uploads.popitem(last=False)
            ups = set()
            self._moments_allowed_uploads[eid] = ups
        else:
            self._moments_allowed_uploads.move_to_end(eid)
        ups.add(source_id)
        if len(ups) > 200:
            self._moments_allowed_uploads[eid] = set(list(ups)[-100:])

    def _note_moment_media_kind(self, pid: str, idx: int, kind: str) -> None:
        if not pid or not kind:
            return
        key = (pid, int(idx))
        self._moments_media_kinds[key] = kind
        self._moments_media_kinds.move_to_end(key)
        while len(self._moments_media_kinds) > _MOMENTS_MEDIA_KINDS_MAX:
            self._moments_media_kinds.popitem(last=False)

    def _stable_moments_ticket(self, eid: str, incoming: str = "") -> str:
        """Keep Moments media URLs cache-stable across reloads/actions within a 10-minute bucket."""
        return make_stable_handoff_ticket(
            f"m:{eid}",
            self.bridge.cfg.telegram.bot_token,
            incoming,
            bucket_secs=_MOMENTS_TICKET_BUCKET_SECS,
            min_remain=_MOMENTS_TICKET_MIN_REMAIN,
        )

    def _get_cached_moment_media(self, key: tuple[str, int, str]) -> tuple[bytes, str, str] | None:
        entry = self._moments_media_cache.get(key)
        if entry is None:
            return None
        raw, mime, etag, exp = entry
        if time.monotonic() >= exp:
            self._moments_media_cache.pop(key, None)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(raw))
            return None
        self._moments_media_cache.move_to_end(key)
        return raw, mime, etag

    def _put_cached_moment_media(self, key: tuple[str, int, str], raw: bytes, mime: str, etag: str) -> None:
        if not raw or len(raw) > _MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES:
            return
        if prev := self._moments_media_cache.pop(key, None):
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(prev[0]))
        self._moments_media_cache[key] = (raw, mime, etag, time.monotonic() + _MOMENTS_MEDIA_CACHE_TTL)
        self._moments_media_cache_bytes += len(raw)
        self._moments_media_cache.move_to_end(key)
        while (
            len(self._moments_media_cache) > _MOMENTS_MEDIA_CACHE_MAX_ITEMS
            or self._moments_media_cache_bytes > _MOMENTS_MEDIA_CACHE_MAX_BYTES
        ):
            _, evicted = self._moments_media_cache.popitem(last=False)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(evicted[0]))

    def _evict_moment_media(self, pid: str) -> None:
        if not pid:
            return
        for key in [k for k in self._moments_media_cache if k[0] == pid]:
            evicted = self._moments_media_cache.pop(key, None)
            if evicted is not None:
                self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(evicted[0]))
        for key in [k for k in self._moments_media_kinds if k[0] == pid]:
            self._moments_media_kinds.pop(key, None)

    async def _read_bounded_moment_media(
        self, pid: str, idx: int, variant: str, max_bytes: int,
    ) -> tuple[bytes, str] | None:
        """Read one Moments media copy up to `max_bytes`; returns None if larger (avoids buffering huge videos)."""
        if not hasattr(self.bridge.wx, "open_moment_media_stream"):
            raw, mime = await self.bridge.wx.moment_media(pid, idx, variant=variant)
            return (raw, mime) if len(raw) <= max_bytes else None
        async with self.bridge.wx.open_moment_media_stream(pid, idx, variant=variant) as upstream:
            if upstream.status_code not in (200, 206):
                raise WeChatError(502, "moment_media_unavailable", True)
            cl_raw = (upstream.headers.get("content-length") or "").strip()
            if cl_raw.isdigit() and int(cl_raw) > max_bytes:
                return None
            mime = (upstream.headers.get("content-type") or "application/octet-stream").split(";")[0].strip().lower()
            buf = bytearray()
            async for chunk in upstream.aiter_bytes(_MOMENTS_STREAM_CHUNK_BYTES):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    return None
                buf.extend(chunk)
            if not buf:
                raise WeChatError(502, "moment_media_unavailable", True)
            return bytes(buf), mime

    async def _fetch_moment_media(self, pid: str, idx: int, variant: str) -> tuple[bytes, str, str]:
        """Fetch, transcode (WXGF/video poster), ETag-hash, and LRU-cache Moments media with singleflight dedup."""
        key = (pid, idx, variant)
        if cached := self._get_cached_moment_media(key):
            return cached

        task = self._moments_media_inflight.get(key)
        if task is None:
            async def _run() -> tuple[bytes, str, str]:
                fell_back_to_full = False
                is_video = self._moments_media_kinds.get((pid, idx)) == "video"
                try:
                    if variant == "thumb" and is_video:
                        got = await self._read_bounded_moment_media(
                            pid, idx, "thumb", _MOMENTS_VIDEO_THUMB_FALLBACK_MAX_BYTES,
                        )
                        if got is None:
                            raise WeChatError(404, "moment_media_unavailable", False)
                        raw, mime = got
                    else:
                        raw, mime = await self.bridge.wx.moment_media(pid, idx, variant=variant)
                except WeChatError as thumb_err:
                    if variant != "thumb":
                        raise
                    try:
                        if is_video:
                            got_full = await self._read_bounded_moment_media(
                                pid, idx, "full", _MOMENTS_VIDEO_THUMB_FALLBACK_MAX_BYTES,
                            )
                            if got_full is None:
                                raise thumb_err from None
                            raw, mime = got_full
                        else:
                            raw, mime = await self.bridge.wx.moment_media(pid, idx, variant="full")
                    except WeChatError as full_err:
                        if full_err.code == "moment_media_full_not_offered":
                            raise thumb_err from None
                        raise
                    fell_back_to_full = True

                if mime == "image/x-wxgf":
                    ffmpeg = stickers.find_ffmpeg()
                    if ffmpeg:
                        try:
                            def _decode_wxgf_jpeg(data: bytes, ff: str) -> bytes:
                                im = stickers.wxgf_to_image(data, ff)
                                buf = io.BytesIO()
                                stickers.on_white(im).save(buf, "JPEG", quality=88, progressive=True)
                                return buf.getvalue()

                            raw = await stickers.run_in_media_executor(_decode_wxgf_jpeg, raw, ffmpeg)
                            mime = "image/jpeg"
                        except Exception:
                            pass
                elif mime.startswith("video/") and variant == "thumb":
                    meta = await stickers.run_in_media_executor(stickers.extract_video_meta_and_thumb, raw)
                    if meta and meta[3]:
                        raw = meta[3]
                        mime = "image/jpeg"
                elif not mime.startswith("video/"):
                    mime = _sniff_web_image_mime(raw, mime)

                etag = f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
                self._put_cached_moment_media(key, raw, mime, etag)
                if fell_back_to_full and not mime.startswith("video/"):
                    self._put_cached_moment_media((pid, idx, "full"), raw, mime, etag)
                return raw, mime, etag

            task = asyncio.create_task(_run())
            self._moments_media_inflight[key] = task

            def _cleanup(t: asyncio.Task, k: tuple[str, int, str] = key) -> None:
                if self._moments_media_inflight.get(k) is t:
                    self._moments_media_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def prewarm_moments_media(self, posts: list[dict], *, single_post: bool = False) -> None:
        """Warm top visible Moments thumbnails (and first single-photo full images) with bounded concurrency."""
        targets: list[tuple[str, int, str]] = []
        seen: set[tuple[str, int, str]] = set()
        thumb_count = 0
        full_count = 0

        def _add(pid: str, idx: int, variant: str) -> None:
            k = (pid, idx, variant)
            if k not in seen and self._get_cached_moment_media(k) is None:
                seen.add(k)
                targets.append(k)

        for p_idx, post in enumerate(posts[:_MOMENTS_PREWARM_POSTS]):
            if not isinstance(post, dict) or post.get("deleted"):
                continue
            pid = str(post.get("id") or "").strip()
            if not pid:
                continue
            media_list = [m for m in (post.get("media") or []) if isinstance(m, dict)]
            photos = [m for m in media_list if m.get("kind") != "video"]
            for m in media_list:
                if thumb_count >= _MOMENTS_PREWARM_THUMBS_MAX:
                    break
                idx = int(m.get("index", 0))
                _add(pid, idx, "thumb")
                thumb_count += 1
            full_photos = [m for m in photos if m.get("full") is not False]
            if full_photos and full_count < _MOMENTS_PREWARM_FULL_MAX:
                if single_post:
                    for ph in full_photos[:_MOMENTS_PREWARM_FULL_MAX - full_count]:
                        _add(pid, int(ph.get("index", 0)), "full")
                        full_count += 1
                elif p_idx < 2 and len(photos) == 1:
                    idx0 = int(full_photos[0].get("index", 0))
                    _add(pid, idx0, "full")
                    full_count += 1

        if not targets:
            return

        async def _warm_one(pid: str, idx: int, variant: str) -> None:
            async with self._moments_prewarm_sem:
                try:
                    await self._fetch_moment_media(pid, idx, variant)
                except Exception:
                    return

        await asyncio.gather(*(_warm_one(p, i, v) for p, i, v in targets), return_exceptions=True)

    def _maybe_prewarm_moments_media(self, posts: list[dict], *, single_post: bool = False) -> None:
        if self._bg_prewarm_enabled and posts and getattr(self.bridge, "wx_ready", False):
            self._spawn(self.prewarm_moments_media(posts, single_post=single_post))

    async def _resolve_moment_name(
        self,
        name_cache: dict[str, str | asyncio.Task[str]] | None,
        uid: str | None,
        fallback: str | None = None,
    ) -> str:
        """Singleflight-deduplicated person name lookup shared across concurrent Moments enrichment."""
        uid_s = str(uid or "").strip()
        if name_cache is None or not uid_s:
            return await self.bridge._moment_person_name(uid, fallback)
        hit = name_cache.get(uid_s)
        if isinstance(hit, str):
            return hit
        if isinstance(hit, asyncio.Task):
            return await asyncio.shield(hit)

        async def _fetch() -> str:
            try:
                resolved = await self.bridge._moment_person_name(uid_s, fallback)
            except Exception:
                if name_cache.get(uid_s) is task:
                    name_cache.pop(uid_s, None)
                raise
            name_cache[uid_s] = resolved
            return resolved

        task: asyncio.Task[str] = asyncio.create_task(_fetch())
        name_cache[uid_s] = task
        return await asyncio.shield(task)

    async def _enrich_moment_for_web(
        self, post: dict, eid: str, ticket: str, seen_uids: set[str], seen_pids: set[str],
        *, name_cache: dict[str, str | asyncio.Task[str]] | None = None,
    ) -> dict:
        pid = str(post.get("id") or "")
        deleted = bool(post.get("deleted"))
        if pid and not deleted:
            seen_pids.add(pid)
        author_id = str(post.get("author") or "").strip()
        if author_id:
            seen_uids.add(author_id)

        cache: dict[str, str | asyncio.Task[str]] = name_cache if name_cache is not None else {}

        # Pre-collect unique user IDs (author + likes + comments + replyTo) and resolve concurrently.
        pending_lookups: dict[str, str | None] = {}

        def _queue_uid(uid: str, fb: object = None) -> None:
            if not uid:
                return
            seen_uids.add(uid)
            if uid not in pending_lookups:
                pending_lookups[uid] = str(fb) if fb else None
            elif not pending_lookups[uid] and fb:
                pending_lookups[uid] = str(fb)

        _queue_uid(author_id, post.get("authorName"))
        raw_likes = [lk for lk in (post.get("likes") or []) if isinstance(lk, dict)]
        for lk in raw_likes:
            _queue_uid(str(lk.get("user") or "").strip(), lk.get("name"))
        raw_comments = [cm for cm in (post.get("comments") or []) if isinstance(cm, dict)]
        for cm in raw_comments:
            _queue_uid(str(cm.get("user") or "").strip(), cm.get("name"))
            rt = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
            if rt:
                _queue_uid(str(rt.get("user") or "").strip())

        if pending_lookups:
            await asyncio.gather(*(
                self._resolve_moment_name(cache, u, fb) for u, fb in pending_lookups.items()
            ))

        async def _name(uid: str | None, fallback: str | None = None) -> str:
            return await self._resolve_moment_name(cache, uid, fallback)

        author_name = await _name(author_id, post.get("authorName"))
        avatar_url = (
            self._append_avatar_ver(
                f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author_id, safe='')}?ticket={quote(ticket, safe='')}",
                author_id,
            )
            if author_id else ""
        )

        media_out: list[dict] = []
        if not deleted:
            for pos, item in enumerate(post.get("media") or []):
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index", pos))
                mkind = str(item.get("kind") or "image")
                self._note_moment_media_kind(pid, idx, mkind)
                has_full = item.get("full") is not False
                base_m = f"{self.prefix}/moments/{quote(eid)}/media/{quote(pid, safe='')}/{idx}"
                t_q = quote(ticket, safe="")
                media_out.append({
                    "index": idx,
                    "kind": mkind,
                    "full": has_full,
                    "width": item.get("width"),
                    "height": item.get("height"),
                    "durationSeconds": item.get("durationSeconds"),
                    "thumbUrl": f"{base_m}?variant=thumb&ticket={t_q}",
                    "fullUrl": f"{base_m}?variant=full&ticket={t_q}" if has_full else "",
                })

        share_out = None
        if not deleted and isinstance(post.get("share"), dict):
            sh = post["share"]
            s_icon, s_label, safe_url = _moment_share_meta(sh)
            audio_url = _safe_http_url(sh.get("audioUrl") or sh.get("lowAudioUrl"))
            open_target = safe_url or audio_url
            share_out = {
                "kind": str(sh.get("kind") or "link"),
                "icon": s_icon,
                "kindLabel": s_label,
                "title": replace_wx_emojis(str(sh.get("title") or "").strip()),
                "subtitle": replace_wx_emojis(str(sh.get("subtitle") or "").strip()),
                "album": replace_wx_emojis(str(sh.get("album") or "").strip()),
                "source": str(sh.get("source") or "").strip(),
                "url": safe_url,
                "readerUrl": self.reader_page_url(open_target, back=True) if open_target else "",
                "audioUrl": audio_url,
                "coverUrl": _safe_http_url(sh.get("coverUrl")),
                "appId": str(sh.get("appId") or "").strip(),
                "itemId": str(sh.get("itemId") or "").strip(),
                "liveStatus": str(sh.get("liveStatus") or "").strip(),
            }

        loc_label = _format_moment_location(post.get("location"))
        loc_out = {"label": loc_label} if loc_label else None

        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()

        likes_out: list[dict] = []
        for lk in raw_likes:
            lu = str(lk.get("user") or "").strip()
            likes_out.append({"user": lu, "name": await _name(lu, lk.get("name"))})

        comments_out: list[dict] = []
        for cm in raw_comments:
            cid = str(cm.get("id") or "").strip()
            cu = str(cm.get("user") or "").strip()
            rt = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
            rt_user = str(rt.get("user") or "").strip() if rt else ""
            rt_id = str(rt.get("id") or "").strip() if rt else ""
            rt_name = await _name(rt_user) if rt_user else ""
            is_own = bool(self_id and cu == self_id)
            can_delete = bool(is_own and cid.isdigit() and int(cid) > 0)
            comments_out.append({
                "id": cid,
                "user": cu,
                "name": await _name(cu, cm.get("name")),
                "isOwn": is_own,
                "canDelete": can_delete,
                "replyToId": rt_id,
                "replyToUser": rt_user,
                "replyToName": rt_name,
                "text": replace_wx_emojis(str(cm.get("text") or "").strip()),
                "timeText": _format_wx_moment_rel_time(cm.get("at")),
                "imageCount": int(cm.get("imageCount") or 0),
                "stickerCount": len(cm.get("stickers") or []),
            })

        liked_by_me = bool(post.get("likedByMe")) or (
            bool(self_id) and any(lk["user"] == self_id for lk in likes_out)
        )
        is_own_post = bool(self_id and author_id == self_id)
        can_delete_post = bool(is_own_post and not deleted)
        is_pinned = False if deleted else bool(post.get("pinned"))

        return {
            "id": pid,
            "author": author_id,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": post.get("createdAt"),
            "timeText": _format_wx_moment_rel_time(post.get("createdAt")),
            "text": "" if deleted else replace_wx_emojis(str(post.get("text") or "")),
            "kind": str(post.get("kind") or "text"),
            "media": media_out,
            "share": share_out,
            "location": None if deleted else loc_out,
            "likes": [] if deleted else likes_out,
            "comments": [] if deleted else comments_out,
            "likedByMe": False if deleted else liked_by_me,
            "pinned": is_pinned,
            "deleted": deleted,
            "isOwn": is_own_post,
            "canDelete": can_delete_post,
            "canPin": can_delete_post,
        }

    async def _enrich_notice_for_web(
        self,
        notice: dict,
        eid: str,
        ticket: str,
        seen_uids: set[str],
        seen_pids: set[str],
        *,
        name_cache: dict[str, str | asyncio.Task[str]] | None = None,
    ) -> dict:
        nid = str(notice.get("id") or "").strip()
        mid = str(notice.get("momentId") or "").strip()
        if mid:
            seen_pids.add(mid)
        frm = str(notice.get("from") or "").strip()
        if frm:
            seen_uids.add(frm)
        rt = notice.get("replyTo") if isinstance(notice.get("replyTo"), dict) else None
        rt_user = str(rt.get("user") or "").strip() if rt else ""
        rt_id = str(rt.get("id") or "").strip() if rt else ""
        if rt_user:
            seen_uids.add(rt_user)
        if rt_user:
            from_name, rt_name = await asyncio.gather(
                self._resolve_moment_name(name_cache, frm, notice.get("fromName")),
                self._resolve_moment_name(name_cache, rt_user),
            )
        else:
            from_name = await self._resolve_moment_name(name_cache, frm, notice.get("fromName"))
            rt_name = ""
        avatar_url = (
            self._append_avatar_ver(
                f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(frm, safe='')}?ticket={quote(ticket, safe='')}",
                frm,
            )
            if frm else ""
        )
        return {
            "id": nid,
            "kind": str(notice.get("kind") or "other"),
            "momentId": mid,
            "from": frm,
            "fromName": from_name,
            "fromAvatarUrl": avatar_url,
            "text": replace_wx_emojis(str(notice.get("text") or "").strip()),
            "commentId": str(notice.get("commentId") or "").strip(),
            "replyToId": rt_id,
            "replyToUser": rt_user,
            "replyToName": rt_name,
            "at": notice.get("at"),
            "timeText": _format_wx_moment_rel_time(notice.get("at")),
            "unread": bool(notice.get("unread")),
            "relatedToMe": bool(notice.get("relatedToMe")),
        }

    async def _moments_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request, max_bytes=_MOMENTS_JSON_MAX_BYTES)
        if err_resp is not None:
            return err_resp
        err = self._authorize_moments(
            eid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        ticket = self._stable_moments_ticket(eid, str(payload.get("ticket") or ""))
        seen_uids: set[str] = set()
        seen_pids: set[str] = set()
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if self_id:
            seen_uids.add(self_id)

        action = str(payload.get("action") or "").strip()
        author = str(payload.get("author") or "").strip()
        moment_id = str(payload.get("momentId") or "").strip()
        before = str(payload.get("before") or "").strip() or None
        refresh = bool(payload.get("refresh"))
        try:
            limit = max(1, min(30, int(payload.get("limit") or 12)))
        except (TypeError, ValueError):
            limit = 12

        async def _build_profile(uid: str, fallback_name: str = "朋友圈", *, include_cover: bool = True) -> dict:
            uid_s = (uid or "").strip()
            is_own = bool(include_cover and (not uid_s or uid_s == self_id))
            signature = ""
            cover_url = ""
            cover_offset = 0
            cover_rev = ""
            avatar_rev = ""
            avatar_avail = True
            own_nick = ""
            if is_own:
                try:
                    own_prof = await self.bridge.wx.own_profile(refresh=refresh)
                except (WeChatError, httpx.HTTPError):
                    own_prof = None
                if isinstance(own_prof, dict):
                    uname = str(own_prof.get("username") or "").strip()
                    if uname and not self_id:
                        self.bridge._set_self_wxid(uname)
                    if uname and not uid_s:
                        uid_s = uname
                    own_nick = str(own_prof.get("nickname") or "").strip()
                    signature = replace_wx_emojis(str(own_prof.get("signature") or "").strip())
                    avatar_avail = bool(own_prof.get("avatarAvailable", True))
                    avatar_rev = str(own_prof.get("avatarRevision") or "").strip()
                    cover_url, cover_offset, cover_rev = self._moments_cover_meta(eid, ticket, own_prof.get("cover"))
                    self._prewarm_own_hero(
                        avatar_rev=avatar_rev,
                        avatar_available=avatar_avail,
                        cover_rev=cover_rev,
                        cover_available=bool(cover_url),
                    )
            elif include_cover and uid_s:
                try:
                    ct = await self.bridge.wx.contact(uid_s)
                except (WeChatError, httpx.HTTPError):
                    ct = None
                if isinstance(ct, dict):
                    signature = replace_wx_emojis(str(ct.get("signature") or "").strip())

            if uid_s:
                seen_uids.add(uid_s)
                if is_own or uid_s == self_id:
                    if own_nick:
                        pname = replace_wx_emojis(own_nick)
                    else:
                        remark, nick = await self.bridge._contact_names(uid_s)
                        pname = replace_wx_emojis(remark or nick or "我")
                else:
                    pname = await self.bridge._moment_person_name(uid_s)
                av_url = self._append_avatar_ver(
                    f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(uid_s, safe='')}?ticket={quote(ticket, safe='')}",
                    uid_s,
                    explicit_ver=avatar_rev if is_own else "",
                )
                return {
                    "id": uid_s,
                    "name": pname,
                    "avatarUrl": av_url,
                    "signature": signature,
                    "coverUrl": cover_url,
                    "coverOffset": cover_offset,
                    "coverRevision": cover_rev,
                    "canEditCover": is_own,
                }
            return {
                "id": "",
                "name": replace_wx_emojis(own_nick) if own_nick else fallback_name,
                "avatarUrl": "",
                "signature": signature,
                "coverUrl": cover_url,
                "coverOffset": cover_offset,
                "coverRevision": cover_rev,
                "canEditCover": is_own,
            }

        try:
            if action in ("like", "unlike"):
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                raw_post = (
                    await self.bridge.wx.like_moment(moment_id)
                    if action == "like" else await self.bridge.wx.unlike_moment(moment_id)
                )
                if not raw_post.get("id"):
                    raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "comment":
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                text = str(payload.get("text") or "").strip()
                if not text:
                    return web.json_response(
                        {"error": "评论内容不能为空"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                if len(text) > 2000:
                    return web.json_response(
                        {"error": "评论内容过长（最多 2000 字）"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                reply_to = str(payload.get("replyTo") or "").strip() or None
                if reply_to and not _MOMENT_ID_RE.fullmatch(reply_to):
                    return web.json_response(
                        {"error": "被回复的评论 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                idem_key = str(payload.get("idempotencyKey") or "").strip()[:200] or f"m-cm-{secrets.token_hex(8)}"
                op = await self.bridge.wx.comment_moment(moment_id, text, reply_to=reply_to, key=idem_key)
                if op.get("state") not in OP_OK:
                    status_code = 409 if op.get("state") == "needs_review" else 502
                    return web.json_response(
                        {"error": _moment_op_error(op), "state": op.get("state")},
                        status=status_code,
                        headers={"Cache-Control": "no-store"},
                    )
                raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "post": enriched,
                        "commentId": str(res_obj.get("commentId") or ""),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_comment":
                comment_id = str(payload.get("commentId") or "").strip()
                if not _MOMENT_ID_RE.fullmatch(moment_id) or not _MOMENT_ID_RE.fullmatch(comment_id):
                    return web.json_response(
                        {"error": "朋友圈动态或评论 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                raw_post = await self.bridge.wx.delete_moment_comment(moment_id, comment_id)
                if not raw_post.get("id"):
                    raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "composer_audience":
                snap = await self._fetch_directory_raw(force=False)
                t_q = quote(ticket, safe="")
                friends_out: list[dict] = []
                for f in snap.get("friends") or []:
                    cid = str(f.get("id") or "").strip()
                    if not cid or cid == self_id or not _is_ordinary_wx_user(cid):
                        continue
                    seen_uids.add(cid)
                    friends_out.append({
                        "id": cid,
                        "name": f.get("name") or cid,
                        "nameRendered": f.get("nameRendered") or f.get("name") or cid,
                        "letter": f.get("letter") or "#",
                        "py": f.get("py") or "",
                        "labelIds": list(f.get("labelIds") or []),
                        "avatarUrl": self._append_avatar_ver(
                            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(cid, safe='')}?ticket={t_q}",
                            cid,
                        ),
                    })
                labels_out = [
                    {"id": lb["id"], "name": lb["name"], "count": lb.get("count", 0)}
                    for lb in (snap.get("labels") or [])
                ]
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "friends": friends_out,
                        "labels": labels_out,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "resolve_link":
                raw_url = str(payload.get("url") or "").strip()
                try:
                    info = await self.resolve_share_link(raw_url, eid=eid, ticket=ticket)
                except ValueError as ve:
                    return web.json_response(
                        {"error": str(ve)}, status=400, headers={"Cache-Control": "no-store"},
                    )
                return web.json_response(
                    {"ticket": ticket, "ok": True, "link": info},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "create_post":
                raw_content = payload.get("content")
                if not isinstance(raw_content, dict):
                    return web.json_response(
                        {"error": MOMENT_ERRORS["invalid_moment_post"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                ckind = str(raw_content.get("kind") or "").strip()
                raw_text = str(raw_content.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
                if len(raw_text.encode("utf-8")) > _MOMENT_POST_TEXT_MAX_BYTES:
                    return web.json_response(
                        {"error": "正文内容过长（最多 64 KB）"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                if _has_disallowed_control_chars(raw_text):
                    return web.json_response(
                        {"error": "正文包含不支持的控制字符"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                allowed_ups = self._moments_allowed_uploads.get(eid) or set()
                used_sources: list[str] = []
                if ckind == "text":
                    if not raw_text.strip():
                        return web.json_response(
                            {"error": "发表文字内容不能为空"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    content_out: dict = {"kind": "text", "text": raw_text}
                elif ckind == "images":
                    raw_srcs = raw_content.get("sources")
                    if not isinstance(raw_srcs, list) or not (1 <= len(raw_srcs) <= _MOMENT_POST_MAX_PHOTOS):
                        return web.json_response(
                            {"error": f"请选择 1 至 {_MOMENT_POST_MAX_PHOTOS} 张图片"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    clean_srcs: list[str] = []
                    for s in raw_srcs:
                        sid = str(s or "").strip()
                        if not sid or sid not in allowed_ups or sid in clean_srcs:
                            return web.json_response(
                                {"error": "图片上传已失效或重复，请重新选择图片"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        clean_srcs.append(sid)
                    used_sources = clean_srcs
                    content_out = {"kind": "images", "text": raw_text, "sources": clean_srcs}
                elif ckind == "video":
                    sid = str(raw_content.get("source") or "").strip()
                    if not sid or sid not in allowed_ups:
                        return web.json_response(
                            {"error": "视频上传已失效，请重新选择视频"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    used_sources = [sid]
                    content_out = {"kind": "video", "text": raw_text, "source": sid}
                elif ckind in ("link", "article"):
                    share_url = _safe_http_url(raw_content.get("url"))
                    if not share_url:
                        return web.json_response(
                            {"error": "请输入有效的 http:// 或 https:// 链接"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    share_title = str(raw_content.get("title") or "").strip()
                    if not share_title:
                        return web.json_response(
                            {"error": "分享卡片标题不能为空"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    if len(share_title) > _MOMENT_SHARE_TITLE_MAX or _has_disallowed_control_chars(share_title):
                        return web.json_response(
                            {"error": "分享卡片标题过长或包含不支持的控制字符"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    cover_obj: dict | None = None
                    cover_src = str(raw_content.get("coverSource") or "").strip()
                    cover_did = str(raw_content.get("coverDraftId") or "").strip()
                    raw_cover_url = str(raw_content.get("coverUrl") or "").strip()
                    cover_url = _safe_http_url(raw_cover_url)
                    if cover_src:
                        if cover_src not in allowed_ups:
                            return web.json_response(
                                {"error": "封面图片上传已失效，请重新选择封面"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        used_sources = [cover_src]
                        cover_obj = {"source": cover_src}
                    elif cover_did:
                        draft = self._get_share_draft(cover_did)
                        await self._ensure_share_draft_cover_ready(draft)
                        if draft is not None and draft.get("coverBytes"):
                            up_media = Media(
                                data=draft["coverBytes"],
                                filename="cover.jpg",
                                mime=draft.get("coverMime") or "image/jpeg",
                            )
                            up = await self.bridge.wx.upload_media(up_media)
                            up_id = str(up.get("id") or "").strip()
                            if not up_id:
                                return web.json_response(
                                    {"error": MOMENT_ERRORS["moment_cover_unavailable"]},
                                    status=502, headers={"Cache-Control": "no-store"},
                                )
                            cover_obj = {"source": up_id}
                    elif raw_cover_url:
                        proxy = str(getattr(self.bridge.cfg.bridge, "article_proxy", "") or "").strip()
                        clean_cover_url, cover_err = await _validate_public_url(
                            cover_url or raw_cover_url, via_proxy=bool(proxy),
                        )
                        if cover_err:
                            return web.json_response(
                                {"error": cover_err},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        cover_obj = {"url": clean_cover_url}

                    content_out = {
                        "kind": ckind,
                        "text": raw_text,
                        "title": share_title,
                        "url": share_url,
                    }
                    if ckind == "article":
                        acc_name = str(raw_content.get("accountName") or "").strip()[:120]
                        if acc_name and not _has_disallowed_control_chars(acc_name):
                            content_out["accountName"] = acc_name
                        acc_id = str(raw_content.get("account") or "").strip()[:128]
                        if acc_id and not _has_disallowed_control_chars(acc_id):
                            content_out["account"] = acc_id
                    if cover_obj is not None:
                        content_out["cover"] = cover_obj
                else:
                    return web.json_response(
                        {"error": MOMENT_ERRORS["invalid_moment_post"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                raw_vis = payload.get("visibility")
                vis_kind = "everyone"
                vis_out: dict | None = None
                if isinstance(raw_vis, dict):
                    vis_kind = str(raw_vis.get("kind") or "everyone").strip()
                    if vis_kind == "everyone":
                        vis_out = {"kind": "everyone"}
                    elif vis_kind == "only_me":
                        vis_out = {"kind": "only_me"}
                    elif vis_kind in ("visible_to", "hidden_from"):
                        v_users: list[str] = []
                        for u in (raw_vis.get("users") or []):
                            us = str(u or "").strip()
                            if not _is_ordinary_wx_user(us):
                                return web.json_response(
                                    {"error": "可见范围仅支持普通微信好友"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if us not in v_users:
                                v_users.append(us)
                        v_labels: list[int] = []
                        for lid in (raw_vis.get("labelIds") or []):
                            try:
                                iv = int(lid)
                            except (TypeError, ValueError):
                                return web.json_response(
                                    {"error": "可见范围标签 ID 无效"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if iv <= 0:
                                return web.json_response(
                                    {"error": "可见范围标签 ID 无效"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if iv not in v_labels:
                                v_labels.append(iv)
                        if (
                            len(v_users) > _MOMENT_POST_MAX_AUDIENCE
                            or len(v_labels) > _MOMENT_POST_MAX_AUDIENCE
                            or (not v_users and not v_labels)
                        ):
                            return web.json_response(
                                {"error": "请至少选择 1 位好友或 1 个标签"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        vis_out = {"kind": vis_kind, "users": v_users, "labelIds": v_labels}
                    else:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["invalid_moment_post"]},
                            status=400, headers={"Cache-Control": "no-store"},
                        )

                raw_mentions = payload.get("mentions")
                mentions_out: list[str] = []
                if isinstance(raw_mentions, list):
                    for u in raw_mentions:
                        us = str(u or "").strip()
                        if not _is_ordinary_wx_user(us):
                            return web.json_response(
                                {"error": "提醒谁看仅支持普通微信好友"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        if us not in mentions_out:
                            mentions_out.append(us)
                if len(mentions_out) > _MOMENT_POST_MAX_MENTIONS:
                    return web.json_response(
                        {"error": f"最多只能提醒 {_MOMENT_POST_MAX_MENTIONS} 位好友"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                if vis_kind == "only_me" and mentions_out:
                    return web.json_response(
                        {"error": "设为「私密（仅自己可见）」时不能提醒他人"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                idem_key = str(payload.get("idempotencyKey") or "").strip()[:200] or f"m-post-{secrets.token_hex(8)}"
                op = await self.bridge.wx.post_moment(
                    content_out,
                    visibility=vis_out,
                    mentions=mentions_out or None,
                    key=idem_key,
                )
                if op.get("state") not in OP_OK:
                    status_code = 409 if op.get("state") == "needs_review" else 502
                    return web.json_response(
                        {"error": _moment_op_error(op, kind="post"), "state": op.get("state")},
                        status=status_code,
                        headers={"Cache-Control": "no-store"},
                    )
                if used_sources and eid in self._moments_allowed_uploads:
                    for sid in used_sources:
                        self._moments_allowed_uploads[eid].discard(sid)
                res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
                new_mid = str(res_obj.get("momentId") or "").strip()
                prof_err = str(res_obj.get("profileError") or "").strip()
                new_post_out = None
                if new_mid and _MOMENT_ID_RE.fullmatch(new_mid):
                    if hasattr(self.bridge, "_mark_self_moment_seen"):
                        self.bridge._mark_self_moment_seen(moment_id=new_mid)
                    try:
                        raw_new = await self.bridge.wx.moment(new_mid)
                        if raw_new.get("id"):
                            new_post_out = await self._enrich_moment_for_web(
                                raw_new, eid, ticket, seen_uids, seen_pids,
                            )
                    except WeChatError:
                        new_post_out = None
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "momentId": new_mid,
                        "post": new_post_out,
                        "profileError": prof_err,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_pin":
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                pinned_flag = payload.get("pinned")
                if not isinstance(pinned_flag, bool):
                    return web.json_response(
                        {"error": "置顶状态参数无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                try:
                    res = await self.bridge.wx.set_moment_pinned(moment_id, pinned_flag)
                except WeChatError as e:
                    if e.status in (404, 405) and e.code in ("request_failed", "method_not_allowed", "route_not_found"):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本不支持朋友圈置顶，请升级至 v4.15.0 及以上"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                res_post = dict(res) if isinstance(res, dict) else {}
                res_post.setdefault("id", moment_id)
                res_post.setdefault("pinned", pinned_flag)
                enriched = await self._enrich_moment_for_web(
                    res_post, eid, ticket, seen_uids, seen_pids,
                )
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "id": str(res_post.get("id") or moment_id),
                        "pinned": bool(enriched.get("pinned")),
                        "post": enriched,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_post":
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                res = await self.bridge.wx.delete_moment(moment_id)
                if hasattr(self.bridge, "_mark_self_moment_seen"):
                    self.bridge._mark_self_moment_seen(moment_id=moment_id)
                if eid in self._moments_allowed_posts:
                    self._moments_allowed_posts[eid].discard(moment_id)
                self._evict_moment_media(moment_id)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "id": str(res.get("id") or moment_id),
                        "profileError": str(res.get("profileError") or ""),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "notices":
                unread_only = bool(payload.get("unread"))
                try:
                    n_limit = max(1, min(100, int(payload.get("limit") or 20)))
                except (TypeError, ValueError):
                    n_limit = 20
                n_page = await self.bridge.wx.moment_notices(
                    unread=unread_only, before=before, limit=n_limit,
                )
                notice_name_cache: dict[str, str | asyncio.Task[str]] = {}
                n_items = list(await asyncio.gather(*(
                    self._enrich_notice_for_web(
                        n, eid, ticket, seen_uids, seen_pids, name_cache=notice_name_cache,
                    )
                    for n in (n_page.get("items") or [])
                )))
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "items": n_items,
                        "next": n_page.get("next"),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "mark_notices_read":
                res = await self.bridge.wx.mark_moment_notices_read()
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "updated": int(res.get("updated") or 0),
                        "upTo": res.get("upTo"),
                        "remoteSync": str(res.get("remoteSync") or "not_needed"),
                        "serviceCode": res.get("serviceCode"),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "feed_status":
                supported, feed_update, unread_notices, latest_notice_avatar = (
                    await self._moments_feed_status_snapshot(eid, ticket, seen_uids)
                )
                self_published = (
                    await self._moments_self_published_snapshot(eid, ticket, seen_uids)
                    if supported else None
                )
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "supported": supported,
                        "feedUpdate": feed_update,
                        "selfPublished": self_published,
                        "unreadNotices": unread_notices,
                        "latestNoticeAvatarUrl": latest_notice_avatar,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if moment_id:
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response({"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                raw_post = await self.bridge.wx.moment(moment_id, refresh=refresh)
                name_cache: dict[str, str] = {}
                enriched = await self._enrich_moment_for_web(
                    raw_post, eid, ticket, seen_uids, seen_pids, name_cache=name_cache,
                )
                profile = await _build_profile(str(raw_post.get("author") or self_id), "动态详情", include_cover=False)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                self._maybe_prewarm_moments_media([enriched], single_post=True)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "mode": "single",
                        "selfId": self_id,
                        "profile": profile,
                        "post": enriched,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            async def _fetch_album_pinned() -> list[dict]:
                if not author or before:
                    return []
                try:
                    p_page = await self.bridge.wx.moments(author=author, pinned=True, limit=20)
                    return [p for p in (p_page.get("items") or []) if isinstance(p, dict)]
                except WeChatError:
                    return []

            page, profile, pinned_raw = await asyncio.gather(
                self.bridge.wx.moments(
                    author=author or None, before=before, limit=limit, refresh=refresh,
                ),
                _build_profile(author or self_id, "朋友圈"),
                _fetch_album_pinned(),
            )
            regular_items = page.get("items") or []
            if pinned_raw:
                merged: list[dict] = []
                seen_ids: set[str] = set()
                for p in pinned_raw:
                    pid_s = str(p.get("id") or "")
                    if not pid_s or pid_s in seen_ids:
                        continue
                    seen_ids.add(pid_s)
                    merged.append({**p, "pinned": True})
                for p in regular_items:
                    pid_s = str(p.get("id") or "") if isinstance(p, dict) else ""
                    if pid_s and pid_s in seen_ids:
                        continue
                    if pid_s:
                        seen_ids.add(pid_s)
                    merged.append(p)
                raw_items = merged
            else:
                raw_items = regular_items
            name_cache = {}
            items = list(await asyncio.gather(*(
                self._enrich_moment_for_web(
                    p, eid, ticket, seen_uids, seen_pids, name_cache=name_cache,
                )
                for p in raw_items
            )))

            unread_notices = 0
            latest_notice_avatar = ""
            feed_status_supported = False
            feed_update: dict | None = None
            self_published: dict | None = None
            page_ids = {str(p.get("id") or "") for p in raw_items if isinstance(p, dict)}
            is_own_album = bool(author and self_id and author == self_id)
            if not author and not before:
                feed_status_supported, feed_update, unread_notices, latest_notice_avatar = (
                    await self._moments_feed_status_snapshot(eid, ticket, seen_uids)
                )
                if feed_status_supported:
                    if feed_update is not None:
                        latest_id = str(feed_update.get("latestMomentId") or "")
                        feed_ts = int(feed_update.get("createdAt") or 0)
                        if refresh or (latest_id and latest_id in page_ids):
                            up_to_arg = feed_ts if 1 <= feed_ts <= 0x7FFF_FFFE else None
                            try:
                                if hasattr(self.bridge.wx, "mark_moments_read"):
                                    await self.bridge.wx.mark_moments_read(up_to=up_to_arg)
                                self._clear_moment_feed_wakeup(latest_id=latest_id, up_to=feed_ts)
                                feed_update = None
                            except WeChatError as e:
                                log.debug("Could not auto-mark Moments feed read: %s", e)
                else:
                    try:
                        u_page = await self.bridge.wx.moment_notices(unread=True, limit=20)
                        u_items = u_page.get("items") or []
                        unread_notices = len(u_items)
                        if u_items:
                            u_from = str(u_items[0].get("from") or "").strip()
                            if u_from:
                                seen_uids.add(u_from)
                                latest_notice_avatar = self._append_avatar_ver(
                                    f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(u_from, safe='')}"
                                    f"?ticket={quote(ticket, safe='')}",
                                    u_from,
                                )
                    except WeChatError:
                        pass

            if not before and (not author or is_own_album):
                self_published = await self._moments_self_published_snapshot(eid, ticket, seen_uids)
                if self_published is not None:
                    sp_id = str(self_published.get("momentId") or "")
                    sp_ts = int(self_published.get("createdAt") or 0)
                    if refresh or (sp_id and sp_id in page_ids):
                        if hasattr(self.bridge, "_mark_self_moment_seen"):
                            self.bridge._mark_self_moment_seen(moment_id=sp_id, up_to=sp_ts)
                        self_published = None

            share_draft_out = None
            if not before and eid.startswith("s_"):
                if draft_obj := self._get_share_draft(eid[2:]):
                    await self._ensure_share_draft_cover_ready(draft_obj)
                    share_draft_out = self._serialize_share_draft(draft_obj, eid, ticket)

            self._note_moments_allowed(eid, seen_uids, seen_pids)
            self._maybe_prewarm_moments_media(items, single_post=False)
            return web.json_response(
                {
                    "ticket": ticket,
                    "mode": "album" if author else "feed",
                    "selfId": self_id,
                    "profile": profile,
                    "items": items,
                    "next": page.get("next"),
                    "notice": page.get("notice") or "",
                    "unreadNotices": unread_notices,
                    "latestNoticeAvatarUrl": latest_notice_avatar,
                    "feedStatusSupported": feed_status_supported,
                    "feedUpdate": feed_update,
                    "selfPublished": self_published,
                    "shareDraft": share_draft_out,
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    def _clear_moment_feed_wakeup(self, *, latest_id: str = "", up_to: int = 0) -> None:
        if up_to > 0 and up_to > int(getattr(self.bridge, "_moment_feed_read_up_to", 0) or 0):
            self.bridge._moment_feed_read_up_to = up_to
        wakeup = getattr(self.bridge, "_moment_feed_wakeup", None)
        if not isinstance(wakeup, dict):
            return
        w_id = str(wakeup.get("latestMomentId") or "")
        w_ts = int(wakeup.get("createdAt") or 0)
        if (latest_id and w_id == latest_id) or (up_to > 0 and (w_ts <= 0 or up_to >= w_ts)):
            self.bridge._moment_feed_wakeup = None

    async def _moments_self_published_snapshot(
        self,
        eid: str,
        ticket: str,
        seen_uids: set[str],
    ) -> dict | None:
        """Build an enriched Mini App wakeup hint from live `moment.published` SSE state (v4.14.0+)."""
        pub = getattr(self.bridge, "_moment_self_published", None)
        if not isinstance(pub, dict):
            return None
        mid = str(pub.get("momentId") or "").strip()
        if not mid:
            return None
        author = str(pub.get("author") or getattr(self.bridge, "_self_wxid", "") or "").strip()
        fallback_name = str(pub.get("authorName") or "").strip()
        author_name = ""
        if author or fallback_name:
            author_name = replace_wx_emojis(
                await self.bridge._moment_person_name(author, fallback_name),
            )
        author_avatar_url = ""
        if author:
            seen_uids.add(author)
            author_avatar_url = self._append_avatar_ver(
                f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author, safe='')}"
                f"?ticket={quote(ticket, safe='')}",
                author,
            )
        try:
            created_at = int(pub["createdAt"]) if pub.get("createdAt") is not None else 0
        except (TypeError, ValueError):
            created_at = 0
        return {
            "momentId": mid,
            "author": author,
            "authorName": author_name,
            "authorAvatarUrl": author_avatar_url,
            "createdAt": created_at,
            "origin": str(pub.get("origin") or "unknown"),
        }

    async def _moments_feed_status_snapshot(
        self,
        eid: str,
        ticket: str,
        seen_uids: set[str],
    ) -> tuple[bool, dict | None, int, str]:
        """Read local `GET /moments/status` (v4.11.0+) and enrich author name/avatar for the Mini App."""
        if not hasattr(self.bridge.wx, "moments_status"):
            return False, None, 0, ""
        try:
            st = await self.bridge.wx.moments_status()
        except WeChatError as e:
            if e.status in (400, 404, 405, 501) or e.code in ("invalid_moments_request", "not_found"):
                return False, None, 0, ""
            log.debug("Could not read local Moments status: %s", e)
            return False, None, 0, ""
        except (httpx.HTTPError, OSError) as e:
            log.debug("Could not read local Moments status: %s", e)
            return False, None, 0, ""

        unread_notices = max(0, int(st.get("unreadNoticeCount") or 0))
        latest_notice_avatar = ""
        if unread_notices > 0:
            try:
                u_page = await self.bridge.wx.moment_notices(unread=True, limit=1)
                u_items = u_page.get("items") or []
                if u_items:
                    u_from = str(u_items[0].get("from") or "").strip()
                    if u_from:
                        seen_uids.add(u_from)
                        latest_notice_avatar = self._append_avatar_ver(
                            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(u_from, safe='')}"
                            f"?ticket={quote(ticket, safe='')}",
                            u_from,
                        )
            except WeChatError:
                pass

        feed = st.get("feed")
        feed_update: dict | None = None
        if isinstance(feed, dict):
            latest_id = str(feed.get("latestMomentId") or "").strip()
            author = str(feed.get("author") or "").strip()
            try:
                created_at = int(feed["createdAt"]) if feed.get("createdAt") is not None else 0
            except (TypeError, ValueError):
                created_at = 0
            if feed.get("hasUnread") and latest_id:
                wakeup = getattr(self.bridge, "_moment_feed_wakeup", None)
                fallback_name = ""
                if isinstance(wakeup, dict) and (
                    str(wakeup.get("latestMomentId") or "") == latest_id
                    or (author and str(wakeup.get("author") or "") == author)
                ):
                    fallback_name = str(wakeup.get("authorName") or "").strip()
                author_name = ""
                if author or fallback_name:
                    author_name = replace_wx_emojis(
                        await self.bridge._moment_person_name(author, fallback_name),
                    )
                author_avatar_url = ""
                if author:
                    seen_uids.add(author)
                    author_avatar_url = self._append_avatar_ver(
                        f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author, safe='')}"
                        f"?ticket={quote(ticket, safe='')}",
                        author,
                    )
                feed_update = {
                    "hasUnread": True,
                    "latestMomentId": latest_id,
                    "author": author,
                    "authorName": author_name,
                    "authorAvatarUrl": author_avatar_url,
                    "createdAt": created_at,
                }
            else:
                try:
                    last_read_at = int(feed["lastReadAt"]) if feed.get("lastReadAt") is not None else 0
                except (TypeError, ValueError):
                    last_read_at = 0
                self._clear_moment_feed_wakeup(latest_id=latest_id, up_to=last_read_at)

        return True, feed_update, unread_notices, latest_notice_avatar

    async def _moments_upload(self, request: web.Request) -> web.Response:
        """Stream an image or video from the Moments Mini App composer into daemon `POST /uploads`."""
        eid = request.match_info["eid"]
        err = self._authorize_moments(
            eid,
            init_data=str(request.headers.get("X-Moments-Init-Data") or ""),
            ticket=str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Moments-Sig") or request.query.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        kind = str(request.query.get("kind") or "image").strip().lower()
        if kind not in ("image", "video"):
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                status=400, headers={"Cache-Control": "no-store"},
            )
        max_bytes = _MOMENT_UPLOAD_VID_MAX if kind == "video" else _MOMENT_UPLOAD_IMG_MAX
        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                status=413, headers={"Cache-Control": "no-store"},
            )

        filename = str(request.query.get("filename") or ("video.mp4" if kind == "video" else "photo.jpg")).strip()
        filename = Path(filename).name[:120] or ("video.mp4" if kind == "video" else "photo.jpg")
        req_mime = str(request.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()

        buf = bytearray()
        tmp_path: Path | None = None
        tmp_fp = None
        total = 0
        head = bytearray()

        def _open_spool(initial: bytes) -> tuple[Path, Any]:
            fd, path_s = tempfile.mkstemp(prefix="wx_moment_up_")
            fp = os.fdopen(fd, "wb")
            fp.write(initial)
            return Path(path_s), fp

        async with self._upload_sem:
            try:
                async for chunk in request.content.iter_chunked(256 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                            status=413, headers={"Cache-Control": "no-store"},
                        )
                    if len(head) < 32:
                        head.extend(chunk[: 32 - len(head)])
                    if tmp_fp is None and total > _MOMENT_UPLOAD_MEM_MAX:
                        tmp_path, tmp_fp = await asyncio.to_thread(_open_spool, bytes(buf))
                        buf.clear()
                    if tmp_fp is not None:
                        await asyncio.to_thread(tmp_fp.write, chunk)
                    else:
                        buf.extend(chunk)
                if tmp_fp is not None:
                    await asyncio.to_thread(tmp_fp.close)
                    tmp_fp = None

                if total == 0:
                    return web.json_response(
                        {"error": "上传的文件为空"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                if kind == "image":
                    src_arg: bytes | Path = tmp_path if tmp_path is not None else bytes(buf)
                    prep = await stickers.run_in_media_executor(
                        _prepare_moment_image_upload, src_arg, filename, req_mime,
                    )
                    if prep is None:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    img_bytes, out_name, out_mime = prep
                    if tmp_path is not None:
                        tmp_path.unlink(missing_ok=True)
                        tmp_path = None
                    media = Media(data=img_bytes, filename=out_name, mime=out_mime)
                    out_size = len(img_bytes)
                else:
                    vcheck = _check_moment_video_upload(bytes(head), filename, req_mime)
                    if vcheck is None:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    out_mime, out_ext = vcheck
                    stem = Path(filename).stem[:60] or "video"
                    out_name = f"{stem}{out_ext}"
                    if tmp_path is not None:
                        media = Media(path=tmp_path, filename=out_name, mime=out_mime, byte_size=total)
                    else:
                        media = Media(data=bytes(buf), filename=out_name, mime=out_mime)
                    out_size = total

                up = await self.bridge.wx.upload_media(media)
                src_id = str(up.get("id") or "").strip()
                if not src_id:
                    return web.json_response(
                        {"error": "上传媒体失败，未返回文件 ID"},
                        status=502, headers={"Cache-Control": "no-store"},
                    )
                self._note_moments_upload(eid, src_id)
                ticket = self._stable_moments_ticket(
                    eid, str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
                )
                return web.json_response(
                    {"ticket": ticket, "ok": True, "sourceId": src_id, "kind": kind, "size": out_size},
                    headers={"Cache-Control": "no-store"},
                )
            except WeChatError as e:
                return web.json_response(
                    {"error": _moment_api_error(e)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            finally:
                if tmp_fp is not None:
                    try:
                        await asyncio.to_thread(tmp_fp.close)
                    except Exception:
                        pass
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass

    def _moments_cover_meta(self, eid: str, ticket: str, cover: object) -> tuple[str, int, str]:
        """Extract `(cover_url, cover_offset, cover_revision)` from an `OwnProfileView.cover` object."""
        if not isinstance(cover, dict) or not cover.get("available"):
            return "", 0, ""
        rev = str(cover.get("revision") or "").strip()
        try:
            offset = max(-10000, min(10000, int(cover.get("offset") or 0)))
        except (TypeError, ValueError):
            offset = 0
        url = f"{self.prefix}/moments/{quote(eid)}/cover?ticket={quote(ticket, safe='')}"
        if rev:
            url += f"&v={quote(rev, safe='')}"
        return url, offset, rev

    async def _get_own_cover(self, *, ver: str = "") -> tuple[bytes, str] | None:
        """Singleflight-cached fetch of `GET /profile/cover`."""
        owner = self._directory_identity()
        ver_s = (ver or "").strip()
        now = time.monotonic()
        cached = self._own_cover_cache
        if cached is not None and cached[0] == owner and (not ver_s or cached[1] == ver_s) and now < cached[4]:
            return cached[2], cached[3]

        key = (owner, ver_s)
        task = self._own_cover_inflight.get(key)
        if task is None:
            async def _run() -> tuple[bytes, str] | None:
                if owner != self._directory_identity():
                    return None
                try:
                    got = await self.bridge.wx.own_cover()
                except (WeChatError, httpx.HTTPError, asyncio.TimeoutError):
                    return None
                if got is None or owner != self._directory_identity():
                    return None
                raw, ctype = got
                mime = _sniff_web_image_mime(raw, ctype)
                self._own_cover_cache = (owner, ver_s, raw, mime, time.monotonic() + _MOMENTS_COVER_CACHE_TTL)
                return raw, mime

            task = asyncio.create_task(_run())
            self._own_cover_inflight[key] = task

            def _cleanup(t: asyncio.Task, k: tuple[str, str] = key) -> None:
                if self._own_cover_inflight.get(k) is t:
                    self._own_cover_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def _prewarm_own_hero(
        self,
        *,
        avatar_rev: str | None = None,
        avatar_available: bool | None = None,
        cover_rev: str | None = None,
        cover_available: bool | None = None,
    ) -> None:
        """Prewarm own avatar and Moments cover in background so hero images serve from RAM immediately."""
        if not getattr(self.bridge, "wx_ready", False):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._own_hero_prewarm_task is not None and not self._own_hero_prewarm_task.done():
            return
        owner = self._directory_identity()
        now = time.monotonic()
        av_warm = (
            self._own_avatar_cache is not None
            and self._own_avatar_cache[0] == owner
            and now < self._own_avatar_cache[4]
            and (not avatar_rev or self._own_avatar_cache[1] == avatar_rev)
        )
        cov_warm = (
            self._own_cover_cache is not None
            and self._own_cover_cache[0] == owner
            and now < self._own_cover_cache[4]
            and (not cover_rev or self._own_cover_cache[1] == cover_rev)
        )
        if av_warm and (cov_warm or cover_available is False):
            return

        async def _run() -> None:
            av_r = avatar_rev or ""
            cov_r = cover_rev or ""
            av_ok = avatar_available
            cov_ok = cover_available
            if av_ok is None or cov_ok is None:
                try:
                    prof = await self.bridge.wx.own_profile(refresh=False)
                except (WeChatError, httpx.HTTPError, asyncio.TimeoutError):
                    return
                if not isinstance(prof, dict):
                    return
                if av_ok is None:
                    av_ok = bool(prof.get("avatarAvailable", True))
                    av_r = str(prof.get("avatarRevision") or "").strip()
                if cov_ok is None:
                    cov = prof.get("cover")
                    cov_ok = bool(isinstance(cov, dict) and cov.get("available"))
                    cov_r = str(cov.get("revision") or "").strip() if isinstance(cov, dict) else ""
            jobs = []
            if av_ok:
                jobs.append(self._get_own_avatar(ver=av_r))
            if cov_ok:
                jobs.append(self._get_own_cover(ver=cov_r))
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)

        task = asyncio.create_task(_run())
        self._own_hero_prewarm_task = task

        def _done(t: asyncio.Task) -> None:
            if self._own_hero_prewarm_task is t:
                self._own_hero_prewarm_task = None
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_done)

    async def _moments_cover(self, request: web.Request) -> web.Response:
        """Proxy the logged-in account's Moments cover photo (`GET /profile/cover`) with revision caching."""
        eid = request.match_info["eid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_cover(ver=ver)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, mime = got
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=300"
        return cached_binary_response(request, raw, mime, cache_control=cache_ctl)

    async def _moments_set_cover(self, request: web.Request) -> web.Response:
        """Upload a new Moments cover photo (`PUT /profile/cover`) from the Moments Mini App."""
        eid = request.match_info["eid"]
        err = self._authorize_moments(
            eid,
            init_data=str(request.headers.get("X-Moments-Init-Data") or ""),
            ticket=str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Moments-Sig") or request.query.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        offset, offset_err = parse_cover_offset(str(request.query.get("offset") or ""))
        if offset_err:
            return web.json_response(
                {"error": offset_err},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

        async with self._upload_sem:
            raw_bytes, read_err = await read_bounded_upload(
                request,
                max_bytes=_MOMENT_PROFILE_COVER_MAX_BYTES,
                too_large_error=MOMENT_ERRORS["image_size_limit"],
                empty_error="上传的封面图片为空",
            )
            if read_err is not None:
                return read_err
            if raw_bytes is None:
                raise RuntimeError("Uploaded cover payload unexpectedly missing")
            mime = _sniff_upload_image_mime(raw_bytes)
            if mime is None:
                return web.json_response(
                    {"error": MOMENT_ERRORS["invalid_own_profile_image"]},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )

            try:
                updated = await self.bridge.wx.upload_own_cover(raw_bytes, content_type=mime, offset=offset)
            except WeChatError as e:
                return web.json_response(
                    {"error": _moment_api_error(e)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except httpx.HTTPError as e:
                return web.json_response(
                    {"error": f"更换封面失败：{e}"},
                    status=502,
                    headers={"Cache-Control": "no-store"},
                )

        self._own_cover_cache = None
        ticket = self._stable_moments_ticket(
            eid, str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
        )
        cover_url, cover_offset, cover_rev = self._moments_cover_meta(
            eid, ticket, updated.get("cover") if isinstance(updated, dict) else None,
        )
        return web.json_response(
            {
                "ok": True,
                "ticket": ticket,
                "coverUrl": cover_url,
                "coverOffset": cover_offset,
                "coverRevision": cover_rev,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _moments_draft_cover(self, request: web.Request) -> web.Response:
        """Serve an in-memory share-draft cover thumbnail under same-origin CSP (`img-src 'self'`)."""
        eid = request.match_info["eid"]
        did = request.match_info["did"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        draft = self._get_share_draft(did)
        await self._ensure_share_draft_cover_ready(draft)
        if draft is None or not draft.get("coverBytes"):
            return web.Response(status=404, text="not found")
        return cached_binary_response(
            request,
            draft["coverBytes"],
            draft.get("coverMime") or "image/jpeg",
            cache_control="private, max-age=300",
        )

    async def _moments_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._moments_allowed_avatars.get(eid)
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        is_own = bool(self_id and uid == self_id)
        if (allowed is None or uid not in allowed) and not is_own:
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_avatar(ver=ver) if is_own else await self._get_history_avatar(uid)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        cache_ctl = "private, max-age=3600, immutable" if (is_own and ver) else "private, max-age=300"
        return cached_binary_response(request, raw, content_type, cache_control=cache_ctl)

    async def _proxy_moment_media_stream(
        self, request: web.Request, pid: str, idx: int, variant: str,
    ) -> web.StreamResponse:
        """Stream Moments video / large media directly from daemon with HTTP Range & HEAD pass-through.

        Videos, `HEAD` probes, native `206` streams, and large non-video responses are forwarded directly
        with bounded constant RAM; small non-video images are buffered for WXGF decoding and LRU caching.
        """
        is_head = request.method == "HEAD"
        range_hdr = (request.headers.get("Range") or "").strip() or None
        if_range_hdr = (request.headers.get("If-Range") or "").strip() or None
        inm_hdr = None if range_hdr else ((request.headers.get("If-None-Match") or "").strip() or None)
        try:
            async with self.bridge.wx.open_moment_media_stream(
                pid,
                idx,
                variant=variant,
                range_header=range_hdr,
                if_range=if_range_hdr,
                if_none_match=inm_hdr,
                method="HEAD" if is_head else "GET",
            ) as upstream:
                up_status = upstream.status_code
                up_etag = (upstream.headers.get("etag") or "").strip()
                up_cr = (upstream.headers.get("content-range") or "").strip()
                up_cl_raw = (upstream.headers.get("content-length") or "").strip()
                up_cl = int(up_cl_raw) if up_cl_raw.isdigit() else None
                mime = (
                    upstream.headers.get("content-type") or "application/octet-stream"
                ).split(";")[0].strip().lower()

                if up_status == 304:
                    h304 = {
                        "Cache-Control": "private, max-age=1800, immutable",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    }
                    if up_etag:
                        h304["ETag"] = up_etag
                    return web.Response(status=304, headers=h304)

                if up_status == 416:
                    h416 = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
                    if up_cr:
                        h416["Content-Range"] = up_cr
                    if up_etag:
                        h416["ETag"] = up_etag
                    return web.Response(status=416, headers=h416)

                async def _stream_through(
                    status: int,
                    *,
                    prefix_bytes: bytes = b"",
                    include_cl: bool = True,
                ) -> web.StreamResponse:
                    hdrs = {
                        "Cache-Control": "private, max-age=1800",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    }
                    if up_etag:
                        hdrs["ETag"] = up_etag
                    if status == 206 and up_cr:
                        hdrs["Content-Range"] = up_cr
                    resp = web.StreamResponse(status=status, headers=hdrs)
                    resp.content_type = mime
                    if include_cl and up_cl is not None:
                        resp.content_length = up_cl
                    try:
                        await resp.prepare(request)
                        if is_head:
                            await resp.write_eof()
                            return resp
                        if prefix_bytes:
                            await resp.write(prefix_bytes)
                        async for chunk in upstream.aiter_bytes(_MOMENTS_STREAM_CHUNK_BYTES):
                            if chunk:
                                await resp.write(chunk)
                        await resp.write_eof()
                    except ConnectionError:
                        pass
                    return resp

                # HEAD probes return authoritative metadata headers with no body and never buffer into RAM cache.
                if is_head:
                    return await _stream_through(up_status)

                # Native 206 Partial Content: stream directly with zero full-file buffering.
                if up_status == 206:
                    return await _stream_through(206)

                # Videos or responses larger than cache cap stream 200 directly.
                if mime.startswith("video/") or (
                    up_cl is not None and up_cl > _MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES
                ):
                    return await _stream_through(200)

                # Buffer small non-video item up to cache limit (for WXGF decoding & caching); spill to 200 stream if larger.
                buf = bytearray()
                async for chunk in upstream.aiter_bytes(_MOMENTS_STREAM_CHUNK_BYTES):
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > _MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES:
                        return await _stream_through(200, prefix_bytes=bytes(buf) + chunk)
                    buf.extend(chunk)
                raw = bytes(buf)
                if not raw:
                    raise WeChatError(502, "moment_media_unavailable", True)
                if not mime.startswith("video/"):
                    if mime == "image/x-wxgf":
                        ffmpeg = stickers.find_ffmpeg()
                        if ffmpeg:
                            try:
                                def _decode_wxgf_jpeg(data: bytes, ff: str) -> bytes:
                                    im = stickers.wxgf_to_image(data, ff)
                                    out = io.BytesIO()
                                    stickers.on_white(im).save(out, "JPEG", quality=88, progressive=True)
                                    return out.getvalue()

                                raw = await stickers.run_in_media_executor(_decode_wxgf_jpeg, raw, ffmpeg)
                                mime = "image/jpeg"
                            except Exception:
                                pass
                    else:
                        mime = _sniff_web_image_mime(raw, mime)

                etag = up_etag or f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
                self._put_cached_moment_media((pid, idx, variant), raw, mime, etag)
                headers = {
                    "Cache-Control": "private, max-age=1800, immutable",
                    "ETag": etag,
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                }
                if range_hdr and not if_range_hdr:
                    total = len(raw)
                    rng = _parse_single_range(range_hdr, total)
                    if rng == "invalid":
                        return web.Response(
                            status=416,
                            headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
                        )
                    if rng is not None:
                        start, end = rng
                        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
                        return web.Response(status=206, body=raw[start:end + 1], content_type=mime, headers=headers)
                return web.Response(status=200, body=raw, content_type=mime, headers=headers)
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _moments_media(self, request: web.Request) -> web.StreamResponse:
        eid = request.match_info["eid"]
        pid = request.match_info["pid"]
        idx_s = request.match_info["index"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if not _MOMENT_ID_RE.fullmatch(pid) or not idx_s.isdigit():
            return web.Response(status=404, text="not found")
        allowed_posts = self._moments_allowed_posts.get(eid)
        if allowed_posts is None or pid not in allowed_posts:
            return web.Response(status=403, text="forbidden")
        variant = request.query.get("variant", "full")
        if variant not in ("thumb", "full"):
            variant = "full"
        idx = int(idx_s)

        is_head = request.method == "HEAD"
        cached = self._get_cached_moment_media((pid, idx, variant))
        if cached is None and hasattr(self.bridge.wx, "open_moment_media_stream"):
            is_video = self._moments_media_kinds.get((pid, idx)) == "video"
            if is_head or (variant == "full" and (is_video or request.headers.get("Range"))):
                return await self._proxy_moment_media_stream(request, pid, idx, variant)

        try:
            raw, mime, etag = cached if cached is not None else await self._fetch_moment_media(pid, idx, variant)
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

        headers = {
            "Cache-Control": "private, max-age=1800, immutable",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        inm = (request.headers.get("If-None-Match") or "").strip()
        if inm and not request.headers.get("Range") and (inm == etag or inm == "*"):
            return web.Response(status=304, headers=headers)

        total = len(raw)
        rng = _parse_single_range(request.headers.get("Range"), total)
        if rng == "invalid":
            return web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
            )
        if rng is not None:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return web.Response(status=206, body=raw[start:end + 1], content_type=mime, headers=headers)
        return web.Response(status=200, body=raw, content_type=mime, headers=headers)
