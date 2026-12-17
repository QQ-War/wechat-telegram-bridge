"""Authentication, signed link tokens, handoff tickets, and Mini App start-param prefixes."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import timedelta, timezone
from urllib.parse import parse_qsl

INIT_DATA_MAX_AGE = 24 * 3600
HANDOFF_TICKET_TTL = 1800.0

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
    if max_age and abs((time.time() if now is None else now) - auth_date) > max_age:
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


def make_history_sig(hid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/history/{hid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"HistoryLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, hid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_history_sig(sig: str, hid: str, bot_token: str) -> bool:
    if not sig or not hid or not bot_token:
        return False
    return hmac.compare_digest(make_history_sig(hid, bot_token), sig)


def make_moments_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/moments/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"MomentsLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_moments_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_moments_sig(eid, bot_token), sig)


def make_favorites_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/favorites/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"FavoritesLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_favorites_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_favorites_sig(eid, bot_token), sig)


def make_contact_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/contact/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"ContactLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_contact_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_contact_sig(eid, bot_token), sig)


def make_group_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/group/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"GroupLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_group_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_group_sig(eid, bot_token), sig)


def make_directory_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/directory/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"DirectoryLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_directory_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_directory_sig(eid, bot_token), sig)


def make_red_packet_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/red-packet/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"RedPacketLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_red_packet_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_red_packet_sig(eid, bot_token), sig)


def make_me_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/me/{eid}?sig=...` links when `web_app_name` is unset."""
    secret = hmac.new(b"MeProfileLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_me_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_me_sig(eid, bot_token), sig)


def should_sign_inapp_nav(init_data: str, sig: str, bot_token: str) -> bool:
    """True when a Mini App session authenticated via HMAC `sig` (no valid Telegram `initData`, e.g. keyboard button)."""
    return bool(sig) and not (init_data and verify_init_data(init_data, bot_token) is not None)
