"""Authentication, signed link tokens, handoff tickets, and Mini App start-param prefixes."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import timedelta, timezone
from urllib.parse import parse_qsl

from aiohttp import web

from ..web import load_bytes

INIT_DATA_MAX_AGE = 24 * 3600
INIT_DATA_FUTURE_SKEW = 60.0
HANDOFF_TICKET_TTL = 1800.0
STABLE_TICKET_BUCKET_SECS = 600
STABLE_TICKET_MIN_REMAIN = 300.0
DEFAULT_JSON_MAX_BYTES = 64 * 1024
_MINIAPP_FRAME_ANCESTORS = "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"

# Mini App startapp prefixes sharing the single BotFather Web App URL.
READER_PREFIX = "r_"
HISTORY_PREFIX = "h_"
MOMENTS_PREFIX = "m_"
FAVORITES_PREFIX = "f_"
CONTACT_PREFIX = "c_"
GROUP_PREFIX = "g_"
DIRECTORY_PREFIX = "d_"
RED_PACKET_PREFIX = "p_"
ME_PREFIX = "u_"

_ARTICLE_ID_RE = re.compile(r"[A-Za-z0-9]{8,32}")
_CHINA_TZ = timezone(timedelta(hours=8))


def verify_init_data(init_data: str, bot_token: str, *, max_age: float = INIT_DATA_MAX_AGE,
                     now: float | None = None) -> int | None:
    """Check Telegram Mini App initData (HMAC-SHA256 keyed by the bot token); return the user id or None."""
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    received = data.pop("hash", "")
    if not received or len(data) + 1 != len(pairs):
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
        user = json.loads(data.get("user") or "{}")
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        return None
    cur = time.time() if now is None else now
    if max_age and (auth_date > cur + INIT_DATA_FUTURE_SKEW or cur - auth_date > max_age):
        return None
    return uid


def make_handoff_ticket(token: str, bot_token: str, *, ttl: float = HANDOFF_TICKET_TTL,
                        now: float | None = None) -> str:
    """Sign a short-lived browser handoff ticket bound to `token` after verified Mini App auth."""
    exp = int((time.time() if now is None else now) + ttl)
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_handoff_ticket(ticket: str, token: str, bot_token: str, *, now: float | None = None) -> bool:
    """Verify a browser handoff ticket issued by `make_handoff_ticket`."""
    if not ticket or not token or not bot_token:
        return False
    exp_s, sep, sig = ticket.partition(".")
    if not sep or not exp_s.isdigit() or not sig:
        return False
    exp = int(exp_s)
    cur = time.time() if now is None else now
    if cur > exp:
        return False
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def make_stable_handoff_ticket(
    token: str,
    bot_token: str,
    incoming: str = "",
    *,
    bucket_secs: int = STABLE_TICKET_BUCKET_SECS,
    min_remain: float = STABLE_TICKET_MIN_REMAIN,
    ttl: float = HANDOFF_TICKET_TTL,
    now: float | None = None,
) -> str:
    """Keep Mini App media/avatar URLs cache-stable across reloads while rotating before expiry."""
    cur = time.time() if now is None else now
    if incoming and verify_handoff_ticket(incoming, token, bot_token, now=cur + min_remain):
        return incoming
    bucket_now = float((int(cur) // bucket_secs) * bucket_secs)
    return make_handoff_ticket(token, bot_token, ttl=ttl, now=bucket_now)


def _make_domain_sig(label: bytes, eid: str, bot_token: str) -> str:
    """Compute a 24-hex domain-separated HMAC tag for browser-mode Mini App links."""
    secret = hmac.new(label, bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def _verify_domain_sig(label: bytes, sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(_make_domain_sig(label, eid, bot_token), sig)


def make_history_sig(hid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/history/{hid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"HistoryLink", hid, bot_token)


def verify_history_sig(sig: str, hid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"HistoryLink", sig, hid, bot_token)


def make_moments_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/moments/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"MomentsLink", eid, bot_token)


def verify_moments_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"MomentsLink", sig, eid, bot_token)


def make_favorites_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/favorites/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"FavoritesLink", eid, bot_token)


def verify_favorites_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"FavoritesLink", sig, eid, bot_token)


def make_contact_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/contact/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"ContactLink", eid, bot_token)


def verify_contact_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"ContactLink", sig, eid, bot_token)


def make_group_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/group/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"GroupLink", eid, bot_token)


def verify_group_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"GroupLink", sig, eid, bot_token)


def make_directory_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/directory/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"DirectoryLink", eid, bot_token)


def verify_directory_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"DirectoryLink", sig, eid, bot_token)


def make_red_packet_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/red-packet/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"RedPacketLink", eid, bot_token)


def verify_red_packet_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"RedPacketLink", sig, eid, bot_token)


def make_me_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/me/{eid}?sig=...` links when `web_app_name` is unset."""
    return _make_domain_sig(b"MeProfileLink", eid, bot_token)


def verify_me_sig(sig: str, eid: str, bot_token: str) -> bool:
    return _verify_domain_sig(b"MeProfileLink", sig, eid, bot_token)


def should_sign_inapp_nav(init_data: str, sig: str, bot_token: str) -> bool:
    """True when a Mini App session authenticated via HMAC `sig` (no valid Telegram `initData`, e.g. keyboard button)."""
    return bool(sig) and not (init_data and verify_init_data(init_data, bot_token) is not None)


async def read_json_payload(
    request: web.Request, *, max_bytes: int = DEFAULT_JSON_MAX_BYTES,
) -> tuple[dict, web.Response | None]:
    """Read a bounded JSON object body; return `(payload, None)` or `({}, 413 JSON response)` on overflow."""
    cl_hdr = request.headers.get("Content-Length")
    if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    buf = bytearray()
    try:
        async for chunk in request.content.iter_chunked(64 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                return {}, web.json_response(
                    {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
    except web.HTTPRequestEntityTooLarge:
        return {}, web.json_response(
            {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
        )
    if not buf:
        return {}, None
    try:
        data = json.loads(buf.decode("utf-8"))
    except Exception:
        return {}, None
    return (data if isinstance(data, dict) else {}), None


def render_miniapp_shell(
    template: str | bytes,
    cfg: dict,
    *,
    allow_media: bool = False,
    allow_same_origin_frames: bool = False,
) -> web.Response:
    """Render a Mini App HTML shell directly on UTF-8 bytes with per-request CSP nonce and escaped config JSON."""
    if isinstance(template, bytes):
        raw = template
    elif "<" in template or "\n" in template:
        raw = template.encode("utf-8")
    else:
        raw = load_bytes(template)
    nonce = secrets.token_urlsafe(12)
    cfg_bytes = (
        json.dumps(cfg, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .encode("utf-8")
    )
    body = raw.replace(b"__NONCE__", nonce.encode("ascii")).replace(b"__CFG__", cfg_bytes)
    media_part = "media-src 'self' blob:; " if allow_media else ""
    frame_part = "frame-src 'self'; " if allow_same_origin_frames else ""
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}' 'self'; "
        "style-src 'unsafe-inline'; "
        "connect-src 'self'; "
        f"{frame_part}"
        "img-src 'self' data: blob:; "
        f"{media_part}"
        "base-uri 'none'; "
        "form-action 'none'; "
        f"{_MINIAPP_FRAME_ANCESTORS}"
    )
    return web.Response(
        body=body,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": csp,
        },
    )
