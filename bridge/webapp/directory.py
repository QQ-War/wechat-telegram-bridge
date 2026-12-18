"""WeChat Address Book (通讯录) Mini App routes, pinyin indexing, and RPC."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import lru_cache
import gzip
import json
import logging
import re
import secrets
import time
from urllib.parse import quote

from aiohttp import web

from ..contacts import CHATS_ONLY, _CARD_SYSTEM_IDS, _digest, _esc, ago, friendly, one_line, op_error
from ..emojis import replace_wx_emojis
from ..formatting import _is_official_account, _is_openim
from ..groups import NAME_MAX_BYTES, PICK_MAX, _SYSTEM_IDS, _api_error, op_outcome
from ..labels import validate_label_name
from ..wechat import OP_OK, WeChatError, is_group_id, is_wecom_group_id
from .auth import (
    DIRECTORY_PREFIX,
    make_directory_sig,
    make_handoff_ticket,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_directory_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .contacts import _CONTACT_CACHE_MAX
from .media import cached_binary_response

log = logging.getLogger(__name__)

_DIR_TABS = frozenset({"main", "requests", "chats_only", "groups", "new_group", "labels", "oa", "wecom", "blocked", "add"})
_DIR_SYSTEM_IDS = frozenset(_CARD_SYSTEM_IDS | _SYSTEM_IDS | {"weixin", "qmessage", "tmessage"})
_ALPHA_RE = re.compile(r"[A-Za-z]")
_LABEL_BATCH_MAX = 50
_DIRECTORY_CACHE_TTL = 300.0
_DIRECTORY_CACHE_SOFT_TTL = 60.0
_DIRECTORY_TICKET_BUCKET_SECS = 600
_DIRECTORY_TICKET_MIN_REMAIN = 600.0
_DIR_AVATAR_REFRESH_WINDOW = 120.0
_DIR_AVATAR_REFRESH_MAX = 80
_DIRECTORY_DISK_KEY = "directory:v1"
_DIRECTORY_DISK_FRESH_TTL = 120.0
_DIRECTORY_DISK_STALE_TTL = 7 * 24 * 3600.0
_DIRECTORY_FIRST_WAIT = 0.5
_DIRECTORY_POLL_WAIT = 4.0
_DIRECTORY_PREVIEW_WAIT = 4.0
_DIRECTORY_BG_ACTIVE_WINDOW = 1800.0
_DIRECTORY_PREWARM_BACKOFF_BASE = 30.0
_DIRECTORY_PREWARM_BACKOFF_MAX = 600.0
_GROUP_META_CACHE_TTL = 3600.0
_GROUP_META_CACHE_MAX = 4000
_GROUP_META_DISK_KEY = "directory:group_meta:v1"
_GROUP_META_DISK_TTL = 7 * 24 * 3600.0
_GROUP_META_SEED_NO_VER_TTL = 180.0
_GROUP_ENRICH_MAX_GROUPS = 200
_GROUP_BG_ENRICH_CONCURRENCY = 2
_GROUP_BG_ENRICH_BATCH = 25
_GROUP_BG_ENRICH_YIELD = 0.05
_DIRECTORY_CATALOG_CONCURRENCY = 3
_DIRECTORY_OFFLOAD_THRESHOLD = 200
_DIRECTORY_GZIP_MIN_BYTES = 1024
_DIRECTORY_ENCODE_OFFLOAD_ITEMS = 400
_DIRECTORY_TRANSIENT_PREWARM_CODES = frozenset({
    "profile_unavailable",
    "profile_busy",
    "auth_required",
    "service_stopping",
})
_DIRECTORY_STALE_FALLBACK_CODES = frozenset({
    "profile_unavailable",
    "profile_busy",
    "service_stopping",
})
_GROUP_ENRICH_ABORT_CODES = frozenset({
    "auth_required",
    "service_stopping",
})
_GROUP_META_FIELDS = (
    "isInGroup",
    "savedToContacts",
    "remark",
    "displayName",
    "name",
    "muted",
    "memberCount",
    "quanPin",
    "pinyin",
    "pyInitial",
    "pinyinInitial",
    "remarkQuanPin",
    "remarkPyInitial",
)

# GB2312 Level-1 Hanzi pinyin boundaries (3,755 most common simplified characters, strictly pinyin-ordered).
_GBK_PINYIN_BOUNDS: tuple[tuple[int, str], ...] = (
    (0xB0A1, "A"),
    (0xB0C5, "B"),
    (0xB2C1, "C"),
    (0xB4EE, "D"),
    (0xB6EA, "E"),
    (0xB7A2, "F"),
    (0xB8C1, "G"),
    (0xB9FE, "H"),
    (0xBBF7, "J"),
    (0xBFA6, "K"),
    (0xC0AC, "L"),
    (0xC2E8, "M"),
    (0xC4C3, "N"),
    (0xC5B6, "O"),
    (0xC5BE, "P"),
    (0xC6DA, "Q"),
    (0xC8BB, "R"),
    (0xC8F6, "S"),
    (0xCBFA, "T"),
    (0xCDDA, "W"),
    (0xCEF4, "X"),
    (0xD1B9, "Y"),
    (0xD4D1, "Z"),
)

# Polyphonic surnames & frequent Level-2 Hanzi (surnames + modern given-name characters).
_EXTRA_PINYIN_INITIALS: dict[str, str] = {
    # Common polyphonic surnames (use surname reading at start of contact names)
    "曾": "Z", "单": "S", "仇": "Q", "查": "Z", "区": "O", "解": "X", "朴": "P",
    "盖": "G", "乐": "Y", "种": "C", "繁": "P", "秘": "B", "冼": "X", "覃": "Q",
    "折": "S", "尉": "Y", "翟": "Z", "缪": "M", "柏": "B", "晟": "S",
    # GB2312 Level-2 surnames
    "褚": "C", "窦": "D", "滕": "T", "邬": "W", "臧": "Z", "闵": "M", "昝": "Z",
    "裘": "Q", "贲": "B", "嵇": "J", "荀": "X", "於": "Y", "芮": "R", "羿": "Y",
    "邴": "B", "隗": "W", "宓": "M", "郗": "X", "栾": "L", "钭": "T", "郜": "G",
    "邰": "T", "蔺": "L", "胥": "X", "莘": "S", "逄": "P", "郦": "L", "璩": "Q",
    "濮": "P", "扈": "H", "郏": "J", "晏": "Y", "瞿": "Q", "庾": "Y", "暨": "J",
    "阙": "Q", "殳": "S", "夔": "K", "厍": "S", "晁": "C", "訾": "Z", "阚": "K",
    "乜": "N", "蒯": "K", "竺": "Z", "逯": "L", "岑": "C", "闫": "Y", "佟": "T",
    "佘": "S", "谌": "C", "亓": "Q", "仝": "T", "鄢": "Y", "佴": "N", "沐": "M",
    # Frequent modern given-name / nickname Level-2 characters
    "梓": "Z", "宸": "C", "茗": "M", "岚": "L", "曜": "Y", "璟": "J", "皓": "H",
    "昊": "H", "鑫": "X", "淼": "M", "焱": "Y", "垚": "Y", "琪": "Q", "婷": "T",
    "婧": "J", "婕": "J", "茜": "Q", "萱": "X", "怡": "Y", "馨": "X", "昱": "Y",
    "晔": "Y", "曦": "X", "晖": "H", "炫": "X", "璇": "X", "瑜": "Y", "瑾": "J",
    "瑶": "Y", "玥": "Y", "悦": "Y", "轩": "X", "睿": "R", "涵": "H", "祺": "Q",
    "翊": "Y", "奕": "Y", "亦": "Y", "丞": "C", "骁": "X", "潇": "X", "汐": "X",
    "妍": "Y", "嫣": "Y", "妤": "Y", "婉": "W", "璐": "L", "琳": "L", "琦": "Q",
    "玮": "W", "琛": "C", "煜": "Y", "烨": "Y", "炜": "W", "铭": "M", "铠": "K",
    "铎": "D", "钊": "Z", "钧": "J", "熙": "X", "楠": "N", "榕": "R", "桦": "H",
    "斐": "F", "麟": "L", "麒": "Q", "骐": "Q", "骏": "J", "彦": "Y", "彬": "B",
    "彤": "T", "沛": "P", "泽": "Z", "洋": "Y", "浩": "H", "瀚": "H", "泓": "H",
    "润": "R", "渊": "Y", "清": "Q", "湛": "Z", "澄": "C", "澈": "C", "峻": "J",
    "峥": "Z", "嵘": "R", "嵩": "S", "屹": "Y", "巍": "W", "凯": "K", "楷": "K",
    "硕": "S", "祥": "X", "禧": "X", "喆": "Z", "嘉": "J", "雯": "W",
    "霏": "F", "霓": "N", "霖": "L", "霄": "X", "霁": "J", "颖": "Y",
    "歆": "X", "晗": "H", "昕": "X", "旸": "Y", "昀": "Y", "昂": "A", "昇": "S",
    "旻": "M", "晚": "W", "晴": "Q",
}


@lru_cache(maxsize=4096)
def char_pinyin_initial(ch: str) -> str:
    """Return uppercase `'A'`–`'Z'` pinyin initial for a single character, or `'#'`."""
    if not ch:
        return "#"
    if "A" <= ch <= "Z":
        return ch
    if "a" <= ch <= "z":
        return ch.upper()
    if ch in _EXTRA_PINYIN_INITIALS:
        return _EXTRA_PINYIN_INITIALS[ch]
    try:
        raw = ch.encode("gbk")
    except UnicodeEncodeError:
        return "#"
    if len(raw) != 2:
        return "#"
    code = (raw[0] << 8) | raw[1]
    if code < 0xB0A1 or code > 0xD7F9:
        return "#"
    for bound, letter in reversed(_GBK_PINYIN_BOUNDS):
        if code >= bound:
            return letter
    return "#"


@lru_cache(maxsize=4096)
def _char_sort_token(ch: str) -> str:
    if ch in _EXTRA_PINYIN_INITIALS:
        return _EXTRA_PINYIN_INITIALS[ch].lower() + "~"
    if "A" <= ch <= "Z" or "a" <= ch <= "z" or ch.isdigit():
        return ch.lower()
    try:
        raw = ch.encode("gbk")
        if len(raw) == 2:
            code = (raw[0] << 8) | raw[1]
            if 0xB0A1 <= code <= 0xD7F9:
                init = char_pinyin_initial(ch).lower()
                return f"{init}{code:04x}"
    except UnicodeEncodeError:
        pass
    return f"~{ord(ch):05x}"


def pinyin_initial(text: str, *, py_hint: str = "") -> str:
    """Section index letter (`'A'`–`'Z'` or `'#'`) for a display name (prefers daemon pinyin hint)."""
    hint = (py_hint or "").strip()
    if hint:
        first = hint[0]
        if "A" <= first <= "Z":
            return first
        if "a" <= first <= "z":
            return first.upper()
    s = (text or "").strip()
    if not s:
        return "#"
    return char_pinyin_initial(s[0])


def pinyin_initials(text: str, *, py_hint: str = "") -> str:
    """Compact lowercase pinyin-initials string for fast client-side fuzzy search."""
    parts: list[str] = []
    hint = (py_hint or "").strip().lower()
    if hint:
        parts.append(hint)
    initials = "".join(
        ch_i.lower()
        for ch in (text or "").strip()[:32]
        if (ch_i := char_pinyin_initial(ch)) != "#"
    )
    if initials and initials not in parts:
        parts.append(initials)
    return " ".join(parts)


def pinyin_sort_key(text: str, *, py_hint: str = "") -> tuple[int, str, str]:
    """Deterministic sort key grouping `A`–`Z` first, then `#`, and ordering by pinyin within sections."""
    letter = pinyin_initial(text, py_hint=py_hint)
    rank = (ord(letter) - ord("A")) if ("A" <= letter <= "Z") else 26
    hint = (py_hint or "").strip().lower()
    if hint:
        return (rank, hint, (text or "").lower())
    # Encode characters into a comparable string preserving GB2312 Level-1 pinyin order
    tokens = [_char_sort_token(ch) for ch in (text or "").strip()[:24]]
    return (rank, "".join(tokens), (text or "").lower())


def _extract_py_hint(raw: dict) -> str:
    for key in ("quanPin", "pinyin", "pyInitial", "pinyinInitial", "remarkQuanPin", "remarkPyInitial"):
        val = str(raw.get(key) or "").strip()
        if val and _ALPHA_RE.match(val[0]):
            return val
    return ""


def _extract_openim_company(raw: dict) -> str:
    cls = raw.get("classification")
    if isinstance(cls, dict):
        oi = cls.get("openIm")
        if isinstance(oi, dict):
            for k in ("companyName", "corpName", "shortName", "descWording"):
                v = str(oi.get(k) or "").strip()
                if v:
                    return v
            wordings = oi.get("wordings")
            if isinstance(wordings, list):
                for w in wordings:
                    if isinstance(w, dict):
                        txt = str(w.get("text") or "").strip()
                        if txt:
                            return txt
    for k in ("companyName", "corpName", "openImCompany"):
        v = str(raw.get(k) or "").strip()
        if v:
            return v
    return ""


def _contact_display_name(raw: dict, cid: str) -> str:
    return (
        str(raw.get("remark") or "").strip()
        or str(raw.get("displayName") or "").strip()
        or str(raw.get("nickname") or "").strip()
        or str(raw.get("alias") or "").strip()
        or cid
    )


def _group_display_name(raw: dict, gid: str) -> str:
    return (
        str(raw.get("remark") or "").strip()
        or str(raw.get("displayName") or "").strip()
        or str(raw.get("name") or "").strip()
        or gid
    )


def _extract_label_ids(raw: dict) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for lb in raw.get("labels") or []:
        lid = lb.get("id") if isinstance(lb, dict) else lb
        if lid is None:
            continue
        try:
            n = int(lid)
        except (TypeError, ValueError):
            continue
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _extract_group_meta(detail: dict) -> dict:
    return {k: detail[k] for k in _GROUP_META_FIELDS if k in detail}


def _merge_group_meta(raw: dict, meta: dict) -> dict:
    merged = dict(raw)
    for k, v in meta.items():
        if v is not None or k not in merged:
            merged[k] = v
    return merged


def _can_fallback_to_stale(exc: WeChatError) -> bool:
    if exc.code == "auth_required" or exc.status in (401, 403):
        return False
    return exc.code in _DIRECTORY_STALE_FALLBACK_CODES or exc.retryable or exc.status >= 500


def _encode_json_bytes(payload: dict, use_gzip: bool) -> tuple[bytes, bool]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if use_gzip and len(raw) >= _DIRECTORY_GZIP_MIN_BYTES:
        return gzip.compress(raw, compresslevel=5), True
    return raw, False


def _build_directory_snapshot_sync(
    self_id: str,
    raw_friends: list[dict],
    raw_oa: list[dict],
    raw_threads: list[dict],
    extra_wecom: list[dict],
    enriched_groups: list[tuple[str, dict] | None],
    all_labels: list[dict],
    labels_refresh_pending: bool,
    pending_reqs: int,
    thread_prefs: dict[str, tuple[bool | None, bool | None, bool | None]],
    group_folded: dict[str, bool],
    group_muted: dict[str, bool] | None = None,
) -> tuple[dict, list[tuple[str, dict]]]:
    """Build sorted directory buckets & contact seed candidates (safe to run off the event loop)."""

    def _with_thread_prefs(cid: str, raw: dict) -> dict:
        prefs = thread_prefs.get(cid)
        if not prefs:
            return raw
        enriched = dict(raw)
        if prefs[0] is not None:
            enriched["_threadMuted"] = prefs[0]
        if prefs[1] is not None:
            enriched["_threadPinned"] = prefs[1]
        if prefs[2] is not None:
            enriched["_threadFolded"] = prefs[2]
        return enriched

    allowed_uids: set[str] = set()
    friends_out: list[dict] = []
    wecom_map: dict[str, dict] = {}
    oa_map: dict[str, dict] = {}
    blocked_map: dict[str, dict] = {}
    seen_friends: set[str] = set()
    label_counts: dict[int, int] = {}
    seed_candidates: list[tuple[str, dict]] = []

    def _maybe_collect_seed(cid: str, raw: dict) -> None:
        if (
            raw.get("privacyVersion")
            or raw.get("privacyUnavailable")
            or raw.get("relation") == "non_contact"
        ):
            seed_candidates.append((cid, _with_thread_prefs(cid, raw)))

    def _note_marks(raw: dict) -> tuple[bool, bool]:
        return raw.get("starred") is True, raw.get("blocked") is True

    def _record_blocked(raw: dict, cid: str, *, is_wecom: bool, is_starred: bool) -> None:
        if cid in blocked_map:
            return
        name = _contact_display_name(raw, cid)
        py_hint = _extract_py_hint(raw)
        company = _extract_openim_company(raw) if is_wecom else ""
        allowed_uids.add(cid)
        _maybe_collect_seed(cid, raw)
        blocked_map[cid] = {
            "id": cid,
            "name": name,
            "nameRendered": replace_wx_emojis(name),
            "nickname": str(raw.get("nickname") or "").strip(),
            "remark": str(raw.get("remark") or "").strip(),
            "alias": str(raw.get("alias") or "").strip(),
            "company": company,
            "isWecom": is_wecom,
            "starred": is_starred,
            "blocked": True,
            "letter": pinyin_initial(name, py_hint=py_hint),
            "py": pinyin_initials(name, py_hint=py_hint),
            "_sort": pinyin_sort_key(name, py_hint=py_hint),
        }

    def _is_system(cid: str, raw: dict) -> bool:
        cls = raw.get("classification") or {}
        return (
            not cid
            or cid == self_id
            or cid in _DIR_SYSTEM_IDS
            or cid.endswith("@stranger")
            or cls.get("category") == "system"
        )

    def _record_oa(raw: dict) -> None:
        cid = str(raw.get("id") or raw.get("username") or "").strip()
        if not cid or cid in oa_map or is_group_id(cid) or _is_system(cid, raw):
            return
        if not (_is_official_account(raw) or _is_official_account(cid)):
            return
        name = _contact_display_name(raw, cid)
        py_hint = _extract_py_hint(raw)
        allowed_uids.add(cid)
        oa_map[cid] = {
            "id": cid,
            "name": name,
            "nameRendered": replace_wx_emojis(name),
            "alias": str(raw.get("alias") or "").strip(),
            "letter": pinyin_initial(name, py_hint=py_hint),
            "py": pinyin_initials(name, py_hint=py_hint),
            "_sort": pinyin_sort_key(name, py_hint=py_hint),
        }

    def _record_wecom(raw: dict) -> None:
        cid = str(raw.get("id") or raw.get("username") or "").strip()
        if not cid or cid in wecom_map or cid in blocked_map or is_group_id(cid) or not _is_openim(cid):
            return
        if cid == self_id or cid.endswith("@stranger") or cid.endswith("@kefu.openim"):
            return
        cls = raw.get("classification")
        if isinstance(cls, dict) and cls.get("category") == "openim_customer_service":
            return
        rel = str(raw.get("relation") or "").strip()
        if rel and rel != "friend":
            return
        is_starred, is_blocked = _note_marks(raw)
        if is_blocked:
            _record_blocked(raw, cid, is_wecom=True, is_starred=is_starred)
            return
        name = _contact_display_name(raw, cid)
        py_hint = _extract_py_hint(raw)
        company = _extract_openim_company(raw)
        allowed_uids.add(cid)
        _maybe_collect_seed(cid, raw)
        wecom_map[cid] = {
            "id": cid,
            "name": name,
            "nameRendered": replace_wx_emojis(name),
            "nickname": str(raw.get("nickname") or "").strip(),
            "remark": str(raw.get("remark") or "").strip(),
            "company": company,
            "starred": is_starred,
            "blocked": False,
            "letter": pinyin_initial(name, py_hint=py_hint),
            "py": pinyin_initials(name, py_hint=py_hint),
            "_sort": pinyin_sort_key(name, py_hint=py_hint),
        }

    for raw in raw_friends:
        if not isinstance(raw, dict):
            continue
        cid = str(raw.get("id") or raw.get("username") or "").strip()
        if not cid or is_group_id(cid) or _is_system(cid, raw):
            continue
        if _is_official_account(raw) or _is_official_account(cid):
            _record_oa(raw)
            continue
        if _is_openim(cid):
            _record_wecom(raw)
            continue
        if cid in seen_friends or cid in blocked_map:
            continue
        is_starred, is_blocked = _note_marks(raw)
        if is_blocked:
            _record_blocked(raw, cid, is_wecom=False, is_starred=is_starred)
            continue
        seen_friends.add(cid)
        allowed_uids.add(cid)
        _maybe_collect_seed(cid, raw)
        name = _contact_display_name(raw, cid)
        py_hint = _extract_py_hint(raw)
        privacy = raw.get("privacy") if isinstance(raw.get("privacy"), dict) else {}
        chats_only = bool(privacy.get("chatsOnly"))
        lids = _extract_label_ids(raw)
        for lid in lids:
            label_counts[lid] = label_counts.get(lid, 0) + 1
        friends_out.append({
            "id": cid,
            "name": name,
            "nameRendered": replace_wx_emojis(name),
            "nickname": str(raw.get("nickname") or "").strip(),
            "remark": str(raw.get("remark") or "").strip(),
            "alias": str(raw.get("alias") or "").strip(),
            "letter": pinyin_initial(name, py_hint=py_hint),
            "py": pinyin_initials(name, py_hint=py_hint),
            "chatsOnly": chats_only,
            "starred": is_starred,
            "blocked": False,
            "labelIds": lids,
            "_sort": pinyin_sort_key(name, py_hint=py_hint),
        })

    friends_out.sort(key=lambda item: item["_sort"])
    for item in friends_out:
        item.pop("_sort", None)

    for raw in (*raw_oa, *raw_threads):
        if isinstance(raw, dict) and raw.get("kind") != "group":
            _record_oa(raw)
    for raw in extra_wecom:
        if isinstance(raw, dict):
            _record_wecom(raw)

    oa_out = sorted(oa_map.values(), key=lambda item: item["_sort"])
    for item in oa_out:
        item.pop("_sort", None)

    wecom_out = sorted(wecom_map.values(), key=lambda item: item["_sort"])
    for item in wecom_out:
        item.pop("_sort", None)

    blocked_out = sorted(blocked_map.values(), key=lambda item: item["_sort"])
    for item in blocked_out:
        item.pop("_sort", None)

    groups_out: list[dict] = []
    for entry in enriched_groups:
        if entry is None:
            continue
        gid, raw = entry
        allowed_uids.add(gid)
        name = _group_display_name(raw, gid)
        py_hint = _extract_py_hint(raw)
        mcount = raw.get("memberCount")
        try:
            member_count = int(mcount) if mcount is not None else None
        except (TypeError, ValueError):
            member_count = None
        groups_out.append({
            "id": gid,
            "name": name,
            "nameRendered": replace_wx_emojis(name),
            "remark": str(raw.get("remark") or "").strip(),
            "memberCount": member_count,
            "savedToContacts": bool(raw.get("savedToContacts")),
            "isWecom": is_wecom_group_id(gid),
            "muted": (
                bool(group_muted[gid])
                if (group_muted is not None and gid in group_muted)
                else (bool(raw.get("muted")) if raw.get("muted") is not None else False)
            ),
            "folded": bool(group_folded.get(gid, False)),
            "letter": pinyin_initial(name, py_hint=py_hint),
            "py": pinyin_initials(name, py_hint=py_hint),
            "_sort": (0 if raw.get("savedToContacts") else 1, pinyin_sort_key(name, py_hint=py_hint)),
        })

    groups_out.sort(key=lambda item: item["_sort"])
    for item in groups_out:
        item.pop("_sort", None)

    labels_out = [
        {
            "id": lb["id"],
            "name": lb["name"],
            "sortOrder": lb["sortOrder"],
            "count": label_counts.get(lb["id"], 0),
        }
        for lb in all_labels
    ]

    chats_only_count = sum(1 for f in friends_out if f["chatsOnly"])
    saved_groups_count = sum(1 for g in groups_out if g["savedToContacts"])
    folded_groups_count = sum(1 for g in groups_out if g.get("folded"))
    starred_count = sum(1 for f in friends_out if f.get("starred")) + sum(
        1 for w in wecom_out if w.get("starred")
    )

    snap_out = {
        "friends": friends_out,
        "groups": groups_out,
        "labels": labels_out,
        "labelsRefreshPending": labels_refresh_pending,
        "officialAccounts": oa_out,
        "wecom": wecom_out,
        "blocked": blocked_out,
        "counts": {
            "friends": len(friends_out),
            "starred": starred_count,
            "blocked": len(blocked_out),
            "pendingRequests": pending_reqs,
            "chatsOnly": chats_only_count,
            "groups": len(groups_out),
            "savedGroups": saved_groups_count,
            "foldedGroups": folded_groups_count,
            "labels": len(labels_out),
            "oa": len(oa_out),
            "wecom": len(wecom_out),
        },
        "allowedUids": frozenset(allowed_uids),
    }
    return snap_out, seed_candidates


class DirectoryWebMixin:
    """WeChat Address Book (通讯录) Mini App routes mixed into `WebApp`."""

    def directory_link(self, *, tab: str = "main", signed: bool = False) -> str:
        """Mini App link (`?startapp=d_<tab>`) or signed HTTPS URL for WeChat Address Book."""
        eid = tab if tab in _DIR_TABS else "main"
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={DIRECTORY_PREFIX}{eid}"
        sig = make_directory_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/directory/{quote(eid)}?sig={sig}"

    @staticmethod
    def _resolve_directory_entry(eid: str) -> str | None:
        return eid if eid in _DIR_TABS else None

    def _directory_shell(self, eid: str, *, sig: str = "") -> web.Response:
        resolved = self._resolve_directory_entry(eid)
        safe_eid = resolved or ""
        return render_miniapp_shell(
            "directory.html",
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": safe_eid or "main",
            },
            allow_same_origin_frames=True,
        )

    async def _directory_page(self, request: web.Request) -> web.Response:
        return self._directory_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_directory(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_directory_entry(eid) is None:
            return "通讯录链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或管理通讯录"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"d:{eid}", bot_token)) and not (
                sig and verify_directory_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"d:{eid}", bot_token):
            return ""
        if sig and verify_directory_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开通讯录"

    def _note_directory_allowed_avatars(self, eid: str, uids: set[str]) -> None:
        """Record extra non-snapshot UIDs (e.g. friend requests, discovery hits) allowed for `eid`."""
        av = self._directory_allowed_avatars.get(eid)
        if av is None:
            while len(self._directory_allowed_avatars) >= 40:
                self._directory_allowed_avatars.popitem(last=False)
            av = set()
            self._directory_allowed_avatars[eid] = av
        else:
            self._directory_allowed_avatars.move_to_end(eid)
        for u in uids:
            if u:
                av.add(u)
        if len(av) > 2000:
            self._directory_allowed_avatars[eid] = set(list(av)[-1500:])

    def _is_directory_uid_allowed(self, eid: str, uid: str) -> bool:
        if not uid:
            return False
        if uid in self._directory_snapshot_allowed:
            return True
        extra = self._directory_allowed_avatars.get(eid)
        return bool(extra and uid in extra)

    def _directory_avatar_url(self, eid: str, uid: str, ticket: str) -> str:
        return self._append_avatar_ver(
            f"{self.prefix}/directory/{quote(eid)}/avatar/{quote(uid, safe='')}?ticket={quote(ticket, safe='')}",
            uid,
        )

    def _stable_directory_ticket(self, eid: str, incoming: str = "") -> str:
        """Keep directory avatar URLs cache-stable across navigations/actions within a 10-minute bucket."""
        return make_stable_handoff_ticket(
            f"d:{eid}",
            self.bridge.cfg.telegram.bot_token,
            incoming,
            bucket_secs=_DIRECTORY_TICKET_BUCKET_SECS,
            min_remain=_DIRECTORY_TICKET_MIN_REMAIN,
        )

    def _build_dest_lookup(self) -> Callable[[str], tuple[int, int | None] | None]:
        """Build an O(1) lookup matching `Bridge._dest_for_thread` using 1-3 bulk SQLite queries."""
        b = self.bridge
        store = getattr(b, "store", None)
        if store is None or not (
            hasattr(store, "list_topics")
            and hasattr(store, "list_topic_groups")
            and hasattr(store, "list_threads")
        ):
            return b._dest_for_thread

        dest_map: dict[str, tuple[int, int | None]] = {}
        topics_mode = bool(getattr(b, "topics", False))
        forum_chat = getattr(b, "forum_chat", None)
        oa_forum_chat = getattr(b, "oa_forum_chat", None)

        if topics_mode:
            if oa_forum_chat:
                for wx, tg_topic, _, _ in store.list_topics(oa_forum_chat):
                    dest_map[wx] = (oa_forum_chat, tg_topic)
            if forum_chat and forum_chat != oa_forum_chat:
                for wx, tg_topic, _, _ in store.list_topics(forum_chat):
                    if wx not in dest_map and not (oa_forum_chat and _is_official_account(wx)):
                        dest_map[wx] = (forum_chat, tg_topic)
            for wx, tg_chat, _, _ in store.list_topic_groups():
                if wx not in dest_map and not b._is_forum_chat(tg_chat):
                    dest_map[wx] = (tg_chat, None)
        else:
            if oa_forum_chat:
                for wx, tg_topic, _, _ in store.list_topics(oa_forum_chat):
                    dest_map[wx] = (oa_forum_chat, tg_topic)
            for wx, tg_chat, _, _ in store.list_threads():
                if wx not in dest_map and not (oa_forum_chat and _is_official_account(wx)):
                    dest_map[wx] = (tg_chat, None)
        return dest_map.get

    def _build_group_inapp_url(self, room: str, *, signed: bool = False) -> str:
        url = self.group_link(room, signed=signed)
        if "?startapp=" in url:
            start_param = url.split("?startapp=", 1)[1]
            return f"{self.prefix}/?tgWebAppStartParam={start_param}&back=1"
        if url.startswith(self.base_url):
            rel = url[len(self.base_url):]
            sep = "&" if "?" in rel else "?"
            return f"{self.prefix}{rel}{sep}back=1"
        return ""

    async def _build_requests_list(self, eid: str, ticket: str) -> tuple[list[dict], int]:
        incoming_items: list[dict] = []
        outgoing_items: list[dict] = []
        pending_count = 0
        try:
            inc = await self.bridge.wx.contact_requests(direction="incoming", limit=50)
            incoming_items = inc.get("items") or []
            pending_count = max(
                int(inc.get("pendingIncomingCount") or 0),
                sum(1 for r in incoming_items if r.get("actionable") and r.get("state") != "contact"),
            )
        except WeChatError as e:
            log.info("Directory failed to load incoming requests: %s", e.code)
        try:
            out = await self.bridge.wx.contact_requests(direction="outgoing", limit=30)
            outgoing_items = out.get("items") or []
        except WeChatError as e:
            log.info("Directory failed to load outgoing requests: %s", e.code)

        seen_rids: set[str] = set()
        merged: list[dict] = []
        allowed_uids: set[str] = set()

        for raw in (*incoming_items, *outgoing_items):
            if not isinstance(raw, dict):
                continue
            rid = str(raw.get("id") or "").strip()
            if not rid or rid in seen_rids:
                continue
            seen_rids.add(rid)
            peer = str(raw.get("peerId") or "").strip()
            if peer:
                allowed_uids.add(peer)
            name = str(raw.get("displayName") or peer or "?").strip()
            direction = str(raw.get("direction") or "incoming")
            state = str(raw.get("state") or "")
            actionable = bool(raw.get("actionable")) and direction == "incoming" and state != "contact"
            msg = one_line(raw.get("message"), 160)
            history_out: list[dict] = []
            for h in (raw.get("history") or []):
                if not isinstance(h, dict):
                    continue
                hm = one_line(h.get("message"), 120)
                if hm and hm != msg:
                    history_out.append({
                        "direction": str(h.get("direction") or "incoming"),
                        "message": hm,
                        "messageRendered": replace_wx_emojis(hm),
                        "when": ago(h.get("createdAt")),
                        "ts": int(h.get("createdAt") or 0),
                    })
            history_out.sort(key=lambda x: x["ts"])
            merged.append({
                "id": rid,
                "peerId": peer,
                "isWecom": _is_openim(peer),
                "name": name,
                "nameRendered": replace_wx_emojis(name),
                "direction": direction,
                "state": state,
                "actionable": actionable,
                "version": str(raw.get("version") or ""),
                "message": msg,
                "messageRendered": replace_wx_emojis(msg),
                "when": ago(raw.get("updatedAt")),
                "updatedAt": int(raw.get("updatedAt") or 0),
                "history": history_out[-4:],
                "avatarUrl": self._directory_avatar_url(eid, peer, ticket) if peer else "",
                "canOpenContact": bool(peer and state == "contact" and not is_group_id(peer)),
            })

        # Sort actionable incoming first, then newest updatedAt
        merged.sort(key=lambda r: (0 if r["actionable"] else 1, -r["updatedAt"]))
        if allowed_uids:
            self._note_directory_allowed_avatars(eid, allowed_uids)
        return merged, pending_count

    def _is_wx_online_for_bg(self) -> bool:
        if not getattr(self.bridge, "wx_ready", False):
            return False
        wx_state = getattr(self.bridge, "wx_state", "online")
        return wx_state not in ("signed_out", "disconnected")

    def _mark_directory_used(self) -> None:
        self._directory_last_used_at = time.monotonic()

    def _is_directory_recently_used(self) -> bool:
        last = getattr(self, "_directory_last_used_at", 0.0)
        return last > 0.0 and (time.monotonic() - last) < _DIRECTORY_BG_ACTIVE_WINDOW

    def _prune_idle_directory_caches(self) -> None:
        now = time.monotonic()
        if self._directory_cache is not None:
            _, ts = self._directory_cache
            if (now - ts) >= _DIRECTORY_CACHE_TTL:
                self._directory_cache = None
        if self._group_meta_cache:
            expired = [
                gid for gid, (_, _, ts_m) in self._group_meta_cache.items()
                if (now - ts_m) >= _GROUP_META_CACHE_TTL
            ]
            for gid in expired:
                self._group_meta_cache.pop(gid, None)
                self._group_meta_wall_ts.pop(gid, None)
            if expired:
                self._group_meta_disk_owner = ""

    def _directory_identity(self) -> str:
        """Account-scoped identity key isolating persisted snapshots & avatar caches across accounts."""
        acc = str(getattr(self.bridge.wx, "account", "") or "").strip()
        if not acc:
            return ""
        wxid = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        return f"{acc}:{wxid}"

    def _put_group_meta_cache(
        self,
        gid: str,
        meta: dict | None,
        version: str,
        now: float,
        *,
        wall_ts: float | None = None,
        mark_dirty: bool = True,
    ) -> None:
        self._group_meta_cache[gid] = (meta, version, now)
        self._group_meta_cache.move_to_end(gid)
        self._group_meta_wall_ts[gid] = time.time() if wall_ts is None else float(wall_ts)
        self._group_meta_invalidated.discard(gid)
        if mark_dirty:
            self._group_meta_disk_dirty = True
        while len(self._group_meta_cache) > _GROUP_META_CACHE_MAX:
            evicted_gid, _ = self._group_meta_cache.popitem(last=False)
            self._group_meta_wall_ts.pop(evicted_gid, None)

    def _seed_group_meta_from_detail(self, gid: str, detail: dict, now: float | None = None) -> None:
        """Backfill lightweight directory group metadata when a group is opened in Group Mini App."""
        if not gid or not isinstance(detail, dict) or "isInGroup" not in detail:
            return
        ts = now if now is not None else time.monotonic()
        ver = str(detail.get("version") or "")
        if not ver:
            existing = self._group_meta_cache.get(gid)
            if existing is not None and existing[1]:
                ver = existing[1]
        is_left = detail.get("isInGroup") is False or detail.get("deleted") is True
        meta = None if is_left else _extract_group_meta(detail)
        self._put_group_meta_cache(gid, meta, ver, ts)
        if is_left:
            self._directory_cache = None
            self._directory_dirty = True
            identity = self._directory_identity()
            if identity:
                self._spawn(self._save_group_meta_snapshot(identity))

    def _is_explicit_left(self, gid: str, now_m: float | None = None) -> bool:
        exp = self._group_explicit_left.get(gid, 0.0)
        if exp <= 0.0:
            return False
        cur = time.monotonic() if now_m is None else now_m
        if cur >= exp:
            self._group_explicit_left.pop(gid, None)
            return False
        return True

    def _filter_known_left_groups(self, snap: dict) -> dict:
        """Strip any groups currently tombstoned as left from a cached or disk directory snapshot."""
        groups = snap.get("groups")
        if not isinstance(groups, list) or not groups:
            return snap
        now_m = time.monotonic()
        left_ids = {
            gid for gid, (meta_c, _, _) in self._group_meta_cache.items() if meta_c is None
        }
        for gid in list(self._group_explicit_left):
            if self._is_explicit_left(gid, now_m):
                left_ids.add(gid)
        if not left_ids:
            return snap
        filtered = [g for g in groups if g.get("id") not in left_ids]
        if len(filtered) == len(groups):
            return snap
        out = dict(snap)
        out["groups"] = filtered
        counts = dict(snap.get("counts") or {})
        counts["groups"] = len(filtered)
        counts["savedGroups"] = sum(1 for g in filtered if g.get("savedToContacts"))
        counts["foldedGroups"] = sum(1 for g in filtered if g.get("folded"))
        out["counts"] = counts
        return out

    async def _read_group_meta_disk_entries(self, identity: str) -> dict[str, tuple[dict | None, str, float]]:
        """Read non-expired persisted group metadata entries for `identity` from SQLite."""
        if not identity:
            return {}
        try:
            raw = self.bridge.store.get(_GROUP_META_DISK_KEY)
            if not raw:
                return {}
            if len(raw) >= 65536:
                parsed = await asyncio.to_thread(json.loads, raw)
            else:
                parsed = json.loads(raw)
            if not isinstance(parsed, list) or len(parsed) != 3:
                return {}
            owner, _, entries = parsed
            if owner != identity or not isinstance(entries, dict):
                return {}
            now_wall = time.time()
            out: dict[str, tuple[dict | None, str, float]] = {}
            for gid, rec in entries.items():
                if not isinstance(gid, str) or not gid or not isinstance(rec, list) or len(rec) != 3:
                    continue
                meta_val, ver_val, saved_ts = rec
                if meta_val is not None and not isinstance(meta_val, dict):
                    continue
                try:
                    entry_wall = float(saved_ts)
                except (TypeError, ValueError):
                    continue
                ver_s = str(ver_val or "")
                age = max(0.0, now_wall - entry_wall)
                if age >= _GROUP_META_DISK_TTL:
                    continue
                out[gid] = (meta_val, ver_s, entry_wall)
            return out
        except (ValueError, TypeError):
            log.warning("Ignoring invalid group metadata snapshot")
            return {}
        except Exception:
            log.debug("Could not read group metadata snapshot", exc_info=True)
            return {}

    async def _ensure_group_meta_loaded(self, identity: str) -> None:
        """Lazily restore persisted lightweight group metadata from SQLite into RAM."""
        if not identity or self._group_meta_disk_owner == identity:
            return
        if self._group_meta_clear_disk:
            self._group_meta_disk_owner = identity
            return
        disk_entries = await self._read_group_meta_disk_entries(identity)
        if not disk_entries:
            self._group_meta_disk_owner = identity
            return
        now_m = time.monotonic()
        now_wall = time.time()
        for gid, (meta_val, ver_s, entry_wall) in disk_entries.items():
            if gid in self._group_meta_invalidated or gid in self._group_meta_cache:
                continue
            age = max(0.0, now_wall - entry_wall)
            ts_m = now_m if (ver_s or meta_val is None) else max(0.0, now_m - age)
            self._put_group_meta_cache(gid, meta_val, ver_s, ts_m, wall_ts=entry_wall, mark_dirty=False)
        self._group_meta_disk_owner = identity

    async def _save_group_meta_snapshot(self, identity: str) -> None:
        """Persist lightweight group metadata (including left-group tombstones) to SQLite."""
        if not identity:
            return
        if not (self._group_meta_disk_dirty or self._group_meta_clear_disk or self._group_meta_invalidated):
            return
        try:
            now_m = time.monotonic()
            now_wall = time.time()
            merged: dict[str, list] = {}
            if not self._group_meta_clear_disk:
                disk_entries = await self._read_group_meta_disk_entries(identity)
                for gid, (meta_val, ver_s, entry_wall) in disk_entries.items():
                    if gid in self._group_meta_invalidated:
                        continue
                    merged[gid] = [meta_val, ver_s, entry_wall]
            for gid, (meta_val, ver_s, ts_m) in list(self._group_meta_cache.items()):
                if gid in self._group_meta_invalidated:
                    continue
                entry_wall = self._group_meta_wall_ts.get(gid)
                if entry_wall is None:
                    entry_wall = now_wall - max(0.0, now_m - ts_m)
                age = max(0.0, now_wall - entry_wall)
                if age >= _GROUP_META_DISK_TTL:
                    continue
                merged[gid] = [meta_val, ver_s, entry_wall]
            if len(merged) > _GROUP_META_CACHE_MAX:
                # Keep the most recently saved entries within cap
                ordered = sorted(merged.items(), key=lambda kv: kv[1][2], reverse=True)[:_GROUP_META_CACHE_MAX]
                merged = dict(ordered)
            payload = [identity, now_wall, merged]
            if len(merged) >= _DIRECTORY_ENCODE_OFFLOAD_ITEMS:
                encoded = await asyncio.to_thread(
                    json.dumps, payload, ensure_ascii=False, separators=(",", ":"),
                )
            else:
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self.bridge.store.set(_GROUP_META_DISK_KEY, encoded)
            self._group_meta_disk_dirty = False
            self._group_meta_clear_disk = False
            self._group_meta_invalidated.clear()
            self._group_meta_disk_owner = identity
        except Exception:
            log.warning("Could not save group metadata snapshot", exc_info=True)

    def _lookup_group_meta(self, gid: str, catalog_ver: str, now_m: float) -> tuple[bool, dict | None, bool]:
        """Look up cached per-group metadata -> `(hit, meta_or_None, needs_bg_recheck)`.

        Version-matched entries stay valid across RAM TTLs until `catalog_ver` changes or the 7-day
        disk TTL expires. Versionless entries (or entries seeded without a catalog version) serve
        stale-while-revalidate hits past their soft TTL so large catalogs never drop back to
        `summaryGroups=True` and resurrect left groups.
        """
        meta_entry = self._group_meta_cache.get(gid)
        if meta_entry is None:
            return False, None, False
        meta_c, ver_c, ts_m = meta_entry
        if catalog_ver and ver_c:
            if catalog_ver != ver_c:
                if meta_c is None and self._is_explicit_left(gid, now_m):
                    self._group_meta_cache.move_to_end(gid)
                    return True, None, False
                return False, None, False
            self._group_meta_cache.move_to_end(gid)
            return True, meta_c, False
        if catalog_ver and not ver_c:
            self._group_meta_cache.move_to_end(gid)
            needs_recheck = (now_m - ts_m) >= _GROUP_META_SEED_NO_VER_TTL and not self._is_explicit_left(gid, now_m)
            return True, meta_c, needs_recheck
        self._group_meta_cache.move_to_end(gid)
        needs_recheck = (now_m - ts_m) >= _GROUP_META_CACHE_TTL and not self._is_explicit_left(gid, now_m)
        return True, meta_c, needs_recheck

    def _schedule_bg_group_meta_enrich(
        self,
        identity: str,
        targets: list[tuple[str, str]],
        *,
        force_recheck: bool = False,
    ) -> None:
        """Schedule a singleflight low-concurrency batched background pass to enrich group metadata."""
        if not targets or not identity:
            return
        if not self._bg_prewarm_enabled or not self._is_wx_online_for_bg():
            return
        existing = self._group_meta_enrich_task
        if existing is not None and not existing.done():
            return

        task = asyncio.create_task(
            self.enrich_group_meta_background(identity, list(targets), force_recheck=force_recheck),
        )
        self._group_meta_enrich_task = task

        def _cleanup(t: asyncio.Task) -> None:
            if self._group_meta_enrich_task is t:
                self._group_meta_enrich_task = None
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_cleanup)

    async def _is_self_absent_from_group(self, gid: str, self_id: str) -> bool:
        """Return True when a group's populated member roster proves `self_id` is no longer in the group."""
        if not gid or not self_id:
            return False
        wx = self.bridge.wx
        try:
            state, member = await wx.group_member_status(gid, self_id)
        except WeChatError as e:
            if e.status == 404 or e.code in ("not_found", "group_contact_unavailable"):
                return True
            return False
        if member is not None or state == "present":
            return False
        if state in ("absent", "not_member", "left"):
            return True
        try:
            sample = await wx.group_members_sample(gid, limit=5)
        except WeChatError:
            return False
        if not sample:
            return False
        return not any(
            str(m.get("id") or m.get("username") or "").strip() == self_id
            for m in sample
        )

    async def enrich_group_meta_background(
        self,
        identity: str,
        targets: list[tuple[str, str]],
        *,
        force_recheck: bool = False,
    ) -> int:
        """Low-concurrency batched GET /groups/{id} enrichment with per-batch SQLite persistence."""
        if not targets or not identity:
            return 0
        await self._ensure_group_meta_loaded(identity)
        wx = self.bridge.wx
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        updated_total = 0
        aborted = False
        ok_count = 0
        consec_profile_unavail = 0
        consec_ordinary_profile_unavail = 0
        profile_unavail_targets: list[tuple[str, str]] = []

        async def _fetch_one(gid: str, catalog_ver: str) -> bool:
            nonlocal aborted, ok_count, consec_profile_unavail, consec_ordinary_profile_unavail
            if aborted:
                return False
            async with self._directory_group_bg_sem:
                if aborted or not self._is_wx_online_for_bg() or self._directory_identity() != identity:
                    aborted = True
                    return False
                try:
                    detail = await wx.group(gid)
                except WeChatError as e:
                    if e.status == 404 or e.code in ("not_found", "group_contact_unavailable"):
                        ok_count += 1
                        consec_profile_unavail = 0
                        consec_ordinary_profile_unavail = 0
                        self._put_group_meta_cache(gid, None, catalog_ver, time.monotonic())
                        return True
                    if e.code in _GROUP_ENRICH_ABORT_CODES:
                        aborted = True
                        log.debug("Background group enrichment aborted at %s (%s)", gid, e.code)
                    elif e.code == "profile_unavailable":
                        consec_profile_unavail += 1
                        if not is_wecom_group_id(gid):
                            consec_ordinary_profile_unavail += 1
                        profile_unavail_targets.append((gid, catalog_ver))
                        if (
                            (consec_profile_unavail >= 2 and consec_ordinary_profile_unavail >= 1)
                            or (ok_count == 0 and consec_profile_unavail >= min(4, len(targets)))
                        ):
                            aborted = True
                            log.debug("Background group enrichment aborted at %s (%s)", gid, e.code)
                        else:
                            log.debug("Background group profile_unavailable for %s (deferred)", gid)
                    else:
                        log.debug("Background group detail fetch failed for %s: %s", gid, e.code)
                    return False
            if not isinstance(detail, dict):
                return False
            ok_count += 1
            consec_profile_unavail = 0
            consec_ordinary_profile_unavail = 0
            now_m = time.monotonic()
            if detail.get("isInGroup") is False or detail.get("deleted") is True:
                self._put_group_meta_cache(gid, None, catalog_ver, now_m)
            elif self_id and await self._is_self_absent_from_group(gid, self_id):
                self._put_group_meta_cache(gid, None, catalog_ver, now_m)
            else:
                self._put_group_meta_cache(gid, _extract_group_meta(detail), catalog_ver, now_m)
            return True

        batch_size = max(1, int(_GROUP_BG_ENRICH_BATCH))
        for start in range(0, len(targets), batch_size):
            if aborted or not self._is_wx_online_for_bg() or self._directory_identity() != identity:
                aborted = True
                break
            now_m = time.monotonic()
            batch: list[tuple[str, str]] = []
            for gid, ver in targets[start : start + batch_size]:
                if not force_recheck:
                    hit, _, needs_bg = self._lookup_group_meta(gid, ver, now_m)
                    if hit and not needs_bg:
                        continue
                batch.append((gid, ver))
            if not batch:
                continue
            results = await asyncio.gather(*(_fetch_one(gid, ver) for gid, ver in batch))
            batch_updated = sum(1 for ok in results if ok)
            if batch_updated:
                updated_total += batch_updated
                await self._save_group_meta_snapshot(identity)
            if aborted:
                break
            if _GROUP_BG_ENRICH_YIELD > 0 and (start + batch_size) < len(targets):
                await asyncio.sleep(_GROUP_BG_ENRICH_YIELD)

        # Confirm per-group profile_unavailable entries once when other groups succeeded
        if not aborted and ok_count > 0 and profile_unavail_targets and self._directory_identity() == identity:
            confirmed_updates = 0
            for gid, ver in profile_unavail_targets:
                if not self._is_wx_online_for_bg() or self._directory_identity() != identity:
                    break
                try:
                    detail = await wx.group(gid)
                except WeChatError as e:
                    if e.status == 404 or e.code in ("not_found", "group_contact_unavailable", "profile_unavailable"):
                        self._put_group_meta_cache(gid, None, ver, time.monotonic())
                        confirmed_updates += 1
                    continue
                if isinstance(detail, dict):
                    now_m = time.monotonic()
                    if (
                        detail.get("isInGroup") is False
                        or detail.get("deleted") is True
                        or (self_id and await self._is_self_absent_from_group(gid, self_id))
                    ):
                        self._put_group_meta_cache(gid, None, ver, now_m)
                    else:
                        self._put_group_meta_cache(gid, _extract_group_meta(detail), ver, now_m)
                    confirmed_updates += 1
            if confirmed_updates:
                updated_total += confirmed_updates
                await self._save_group_meta_snapshot(identity)

        if self._directory_identity() == identity:
            cached = self._directory_cache
            if updated_total and aborted:
                if cached is not None:
                    self._directory_cache = None
                    self._directory_dirty = True
            elif not aborted and (updated_total or (cached is not None and cached[0].get("summaryGroups"))):
                if cached is None or cached[0].get("summaryGroups"):
                    self._directory_cache = None
                    self._directory_dirty = True
                    if self._is_wx_online_for_bg():
                        try:
                            await self._fetch_directory_raw(force=True)
                        except Exception:
                            log.debug("Post-enrichment directory refresh failed", exc_info=True)
        return updated_total

    async def _save_directory_snapshot(self, identity: str, snap: dict) -> None:
        """Persist a ticket-free directory snapshot to `bridge.db` for fast cold starts."""
        if not identity:
            return
        try:
            if snap.get("summaryGroups"):
                existing = await self._load_directory_snapshot(identity)
                if existing is not None and not existing[0].get("summaryGroups"):
                    return
            saved = dict(snap, allowedUids=list(snap.get("allowedUids") or ()))
            payload = [identity, time.time(), saved]
            total = len(saved.get("friends") or ()) + len(saved.get("groups") or ())
            if total >= _DIRECTORY_ENCODE_OFFLOAD_ITEMS:
                encoded = await asyncio.to_thread(
                    json.dumps, payload, ensure_ascii=False, separators=(",", ":"),
                )
            else:
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self.bridge.store.set(_DIRECTORY_DISK_KEY, encoded)
        except Exception:
            log.warning("Could not save directory snapshot", exc_info=True)

    async def _load_directory_snapshot(self, identity: str) -> tuple[dict, float] | None:
        """Load an account-scoped persisted snapshot `(snap, age_seconds)` if still within stale TTL."""
        if not identity:
            return None
        try:
            raw = self.bridge.store.get(_DIRECTORY_DISK_KEY)
            if not raw:
                return None
            if len(raw) >= 65536:
                parsed = await asyncio.to_thread(json.loads, raw)
            else:
                parsed = json.loads(raw)
            if not isinstance(parsed, list) or len(parsed) != 3:
                return None
            owner, saved_at, snap = parsed
            if owner != identity or not isinstance(snap, dict):
                return None
            age = time.time() - float(saved_at)
            if age < 0.0 or age >= _DIRECTORY_DISK_STALE_TTL:
                return None
            allowed = snap.get("allowedUids")
            snap["allowedUids"] = frozenset(allowed) if isinstance(allowed, (list, set, frozenset)) else frozenset()
            return snap, age
        except (ValueError, TypeError):
            log.warning("Ignoring invalid directory snapshot")
            return None
        except Exception:
            log.debug("Could not read directory snapshot", exc_info=True)
            return None

    async def _directory_json_response(
        self,
        request: web.Request,
        payload: dict,
        *,
        status: int = 200,
    ) -> web.Response:
        wants_gzip = "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
        total_items = (
            len(payload.get("friends") or ())
            + len(payload.get("groups") or ())
            + len(payload.get("officialAccounts") or ())
            + len(payload.get("wecom") or ())
            + len(payload.get("blocked") or ())
        )
        if total_items >= _DIRECTORY_ENCODE_OFFLOAD_ITEMS:
            body, compressed = await asyncio.to_thread(_encode_json_bytes, payload, wants_gzip)
        else:
            body, compressed = _encode_json_bytes(payload, wants_gzip)
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "Vary": "Accept-Encoding",
        }
        if compressed:
            headers["Content-Encoding"] = "gzip"
        return web.Response(body=body, status=status, headers=headers)

    async def _refresh_directory_bg(self) -> None:
        if not self._is_wx_online_for_bg() or time.monotonic() < self._directory_prewarm_backoff_until:
            return
        try:
            await self._fetch_directory_raw(force=True)
        except WeChatError as e:
            if e.code in _DIRECTORY_TRANSIENT_PREWARM_CODES:
                self._note_directory_prewarm_transient_error(e.code)
            else:
                log.debug("Background directory refresh failed", exc_info=True)
        except Exception:
            log.debug("Background directory refresh failed", exc_info=True)

    def _note_directory_prewarm_transient_error(self, code: str) -> None:
        self._directory_prewarm_failures += 1
        delay = min(
            _DIRECTORY_PREWARM_BACKOFF_MAX,
            _DIRECTORY_PREWARM_BACKOFF_BASE * (2 ** (self._directory_prewarm_failures - 1)),
        )
        self._directory_prewarm_backoff_until = time.monotonic() + delay
        log.debug("Directory prewarm deferred (%s); backing off for %.0fs", code, delay)

    async def prewarm_directory(self, *, force: bool = False) -> None:
        """Warm the full WeChat Address Book snapshot (and hot friend contacts) into RAM."""
        if not self._is_wx_online_for_bg():
            return
        if not force and time.monotonic() < self._directory_prewarm_backoff_until:
            return
        try:
            await self._fetch_directory_raw(force=force)
        except WeChatError as e:
            if e.code in _DIRECTORY_TRANSIENT_PREWARM_CODES:
                self._note_directory_prewarm_transient_error(e.code)
            else:
                log.debug("Directory prewarm failed", exc_info=True)
        except Exception:
            log.debug("Directory prewarm failed", exc_info=True)

    def maybe_prewarm_directory(self, *, only_if_active: bool = False) -> None:
        """Trigger background directory prewarm when live background caching is enabled."""
        if not self._bg_prewarm_enabled or not self._is_wx_online_for_bg():
            return
        if only_if_active:
            if not self._is_directory_recently_used():
                return
        else:
            self._mark_directory_used()
        if time.monotonic() < self._directory_prewarm_backoff_until:
            return
        self._spawn(self.prewarm_directory(force=False))

    async def _fetch_directory_raw(
        self,
        *,
        force: bool = False,
        refresh_groups: bool = False,
        preview: bool = False,
    ) -> dict:
        """Fetch & sort the ticket-independent directory snapshot with TTL cache, SWR & singleflight."""
        now = time.monotonic()
        if not preview and not force and self._directory_cache is not None:
            snap, ts = self._directory_cache
            age = now - ts
            if age < _DIRECTORY_CACHE_TTL:
                if (
                    age >= _DIRECTORY_CACHE_SOFT_TTL
                    and self._directory_inflight is None
                    and time.monotonic() >= self._directory_prewarm_backoff_until
                ):
                    self._spawn(self._refresh_directory_bg())
                return snap

        task = None if (force or refresh_groups or preview) else self._directory_inflight
        if task is None:
            async def _fetch() -> dict:
                wx = self.bridge.wx
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                identity = self._directory_identity()
                catalog_sem = asyncio.Semaphore(_DIRECTORY_CATALOG_CONCURRENCY)

                async def _safe_friends() -> list[dict]:
                    async with catalog_sem:
                        return await wx.list_contacts(
                            relation="friend", limit=200, max_pages=1 if preview else 25,
                        )

                async def _safe_groups() -> list[dict]:
                    async with catalog_sem:
                        try:
                            return await wx.list_groups(limit=200, max_pages=1 if preview else 15)
                        except WeChatError as e:
                            if e.code in _DIRECTORY_TRANSIENT_PREWARM_CODES:
                                log.debug("Directory list_groups deferred: %s", e.code)
                            else:
                                log.info("Directory list_groups failed: %s", e.code)
                            return []

                async def _safe_pending_requests() -> int:
                    async with catalog_sem:
                        try:
                            page = await wx.contact_requests(direction="incoming", actionable=True, limit=1)
                            items = page.get("items") or []
                            return max(int(page.get("pendingIncomingCount") or 0), len(items))
                        except WeChatError:
                            return 0

                async def _safe_labels() -> tuple[list[dict], bool, str]:
                    async with catalog_sem:
                        return await self._fetch_all_contact_labels(force=force)

                async def _safe_oa_search() -> list[dict]:
                    async with catalog_sem:
                        try:
                            return await wx.list_contacts(search="gh_", relation="all", limit=200, max_pages=5)
                        except WeChatError:
                            return []

                async def _safe_threads() -> list[dict]:
                    async with catalog_sem:
                        try:
                            return await wx.list_threads(limit=200)
                        except WeChatError:
                            return []

                if preview:
                    raw_friends, raw_groups = await asyncio.gather(_safe_friends(), _safe_groups())
                    pending_reqs = 0
                    labels_tuple: tuple[list[dict], bool, str] = ([], False, "")
                    raw_oa: list[dict] = []
                    raw_threads: list[dict] = []
                else:
                    (
                        raw_friends,
                        raw_groups,
                        pending_reqs,
                        labels_tuple,
                        raw_oa,
                        raw_threads,
                    ) = await asyncio.gather(
                        _safe_friends(),
                        _safe_groups(),
                        _safe_pending_requests(),
                        _safe_labels(),
                        _safe_oa_search(),
                        _safe_threads(),
                    )
                extra_wecom: list[dict] = []
                if not preview and len(raw_friends) >= 200 * 25:
                    try:
                        extra_wecom = await wx.list_contacts(
                            search="@openim", relation="friend", limit=200, max_pages=5,
                        )
                    except WeChatError:
                        extra_wecom = []
                all_labels, labels_refresh_pending, _ = labels_tuple

                thread_prefs: dict[str, tuple[bool | None, bool | None, bool | None]] = {}
                group_folded: dict[str, bool] = {}
                group_muted: dict[str, bool] = {}

                def _ingest_threads(rows: list[dict]) -> None:
                    for t in rows:
                        if not isinstance(t, dict):
                            continue
                        tid = str(t.get("id") or t.get("peerId") or "").strip()
                        if not tid or tid in _DIR_SYSTEM_IDS:
                            continue
                        has_fold = "folded" in t
                        if t.get("kind") == "group" or is_group_id(tid):
                            if has_fold:
                                group_folded[tid] = bool(t.get("folded"))
                            if isinstance(t.get("muted"), bool):
                                group_muted[tid] = t["muted"]
                            continue
                        t_muted = t.get("muted") if isinstance(t.get("muted"), bool) else None
                        t_pinned = t.get("pinned") if isinstance(t.get("pinned"), bool) else None
                        t_folded = bool(t.get("folded")) if has_fold else None
                        if t_muted is not None or t_pinned is not None or has_fold:
                            prev = thread_prefs.get(tid)
                            thread_prefs[tid] = (
                                t_muted if t_muted is not None else (prev[0] if prev else None),
                                t_pinned if t_pinned is not None else (prev[1] if prev else None),
                                t_folded if has_fold else (prev[2] if prev else None),
                            )

                _ingest_threads(raw_threads)
                if not preview and len(raw_threads) >= 200:
                    try:
                        _ingest_threads(await wx.list_threads(limit=200, folded=True))
                    except WeChatError:
                        pass

                unique_raw_groups: list[tuple[str, dict]] = []
                seen_group_ids: set[str] = set()
                for raw in raw_groups:
                    if not isinstance(raw, dict):
                        continue
                    gid = str(raw.get("id") or raw.get("roomId") or "").strip()
                    if not gid or gid in seen_group_ids or not is_group_id(gid):
                        continue
                    seen_group_ids.add(gid)
                    if raw.get("isInGroup") is False:
                        continue
                    unique_raw_groups.append((gid, raw))

                # Restore persisted lightweight per-group metadata (including left-group tombstones)
                # from SQLite so restarts and idle RAM pruning never lose left-group filtering.
                if identity:
                    await self._ensure_group_meta_loaded(identity)

                # First pass: resolve groups already complete or hitting local metadata caches without I/O.
                resolved_groups: list[tuple[str, dict] | None] = []
                uncached_groups: list[tuple[str, dict, str]] = []
                bg_recheck_targets: list[tuple[str, str]] = []
                large_refresh = bool(
                    refresh_groups and not preview and len(unique_raw_groups) > _GROUP_ENRICH_MAX_GROUPS
                )
                now_m = time.monotonic()
                for gid, raw in unique_raw_groups:
                    if self._is_explicit_left(gid, now_m):
                        continue
                    if isinstance(raw.get("isInGroup"), bool) and "savedToContacts" in raw:
                        resolved_groups.append((gid, raw))
                        continue
                    catalog_ver = str(raw.get("version") or "")
                    if large_refresh:
                        bg_recheck_targets.append((gid, catalog_ver))
                    if not refresh_groups or large_refresh:
                        hit, meta_c, needs_bg = self._lookup_group_meta(gid, catalog_ver, now_m)
                        if hit:
                            if needs_bg and not preview and not large_refresh:
                                bg_recheck_targets.append((gid, catalog_ver))
                            if meta_c is None:
                                continue
                            merged = _merge_group_meta(raw, meta_c)
                            if merged.get("isInGroup") is not False:
                                resolved_groups.append((gid, merged))
                            continue
                        cached_g = self._group_cache.get(gid)
                        if cached_g is not None:
                            (g_c, _, _), ts_c = cached_g
                            if (now_m - ts_c) < 180.0 and "isInGroup" in g_c:
                                meta_from_g = (
                                    None
                                    if (g_c.get("isInGroup") is False or g_c.get("deleted") is True)
                                    else _extract_group_meta(g_c)
                                )
                                self._put_group_meta_cache(gid, meta_from_g, catalog_ver, now_m)
                                if meta_from_g is not None:
                                    resolved_groups.append((gid, _merge_group_meta(raw, meta_from_g)))
                                continue
                    uncached_groups.append((gid, raw, catalog_ver))

                # Adaptively skip blocking N+1 GET /groups/{id} storms on huge uncached group catalogs
                # or preview loads; schedule low-concurrency batched background enrichment instead.
                summary_groups = False
                bg_enrich_targets: list[tuple[str, str]] = []
                if uncached_groups and (preview or len(uncached_groups) > _GROUP_ENRICH_MAX_GROUPS):
                    summary_groups = True
                    for gid, raw, ver in uncached_groups:
                        resolved_groups.append((gid, raw))
                        if not preview:
                            bg_enrich_targets.append((gid, ver))
                    enriched_groups = resolved_groups
                elif uncached_groups:
                    stop_enrich = False
                    aborted_targets: list[tuple[str, str]] = []
                    retry_targets: list[tuple[str, str]] = []
                    profile_unavail_items: list[tuple[str, dict, str]] = []
                    ok_count = 0
                    consec_profile_unavail = 0
                    consec_ordinary_profile_unavail = 0

                    async def _enrich_one(gid: str, raw: dict, catalog_ver: str) -> tuple[str, dict] | None:
                        nonlocal stop_enrich, ok_count, consec_profile_unavail, consec_ordinary_profile_unavail
                        if stop_enrich:
                            aborted_targets.append((gid, catalog_ver))
                            return (gid, raw)
                        async with self._directory_group_sem:
                            if stop_enrich:
                                aborted_targets.append((gid, catalog_ver))
                                return (gid, raw)
                            try:
                                detail = await wx.group(gid)
                            except WeChatError as e:
                                if e.status == 404 or e.code in ("not_found", "group_contact_unavailable"):
                                    ok_count += 1
                                    consec_profile_unavail = 0
                                    consec_ordinary_profile_unavail = 0
                                    self._put_group_meta_cache(gid, None, catalog_ver, time.monotonic())
                                    return None
                                if e.code in _GROUP_ENRICH_ABORT_CODES:
                                    stop_enrich = True
                                    aborted_targets.append((gid, catalog_ver))
                                    log.debug(
                                        "Directory group enrichment aborted at %s (%s); keeping catalog summaries",
                                        gid, e.code,
                                    )
                                elif e.code == "profile_unavailable":
                                    consec_profile_unavail += 1
                                    if not is_wecom_group_id(gid):
                                        consec_ordinary_profile_unavail += 1
                                    profile_unavail_items.append((gid, raw, catalog_ver))
                                    if (
                                        (consec_profile_unavail >= 2 and consec_ordinary_profile_unavail >= 1)
                                        or (ok_count == 0 and consec_profile_unavail >= min(4, len(uncached_groups)))
                                    ):
                                        stop_enrich = True
                                        aborted_targets.extend((g, v) for g, _, v in profile_unavail_items)
                                        log.debug(
                                            "Directory group enrichment aborted at %s (%s); keeping catalog summaries",
                                            gid, e.code,
                                        )
                                    else:
                                        log.debug(
                                            "Directory group profile_unavailable for %s (will confirm)",
                                            gid,
                                        )
                                else:
                                    retry_targets.append((gid, catalog_ver))
                                    log.debug("Directory group detail fetch failed for %s: %s", gid, e.code)
                                return (gid, raw)
                        if not isinstance(detail, dict):
                            return (gid, raw)
                        ok_count += 1
                        consec_profile_unavail = 0
                        consec_ordinary_profile_unavail = 0
                        merged = _merge_group_meta(raw, detail)
                        if merged.get("isInGroup") is False or merged.get("deleted") is True:
                            self._put_group_meta_cache(gid, None, catalog_ver, time.monotonic())
                            return None
                        if self_id and await self._is_self_absent_from_group(gid, self_id):
                            self._put_group_meta_cache(gid, None, catalog_ver, time.monotonic())
                            return None
                        self._put_group_meta_cache(gid, _extract_group_meta(detail), catalog_ver, time.monotonic())
                        return (gid, merged)

                    fetched_groups = list(
                        await asyncio.gather(
                            *(_enrich_one(gid, raw, ver) for gid, raw, ver in uncached_groups),
                        )
                    )
                    # When other groups succeeded (daemon profile is healthy), re-check any isolated
                    # profile_unavailable groups once; a repeatable 409 profile_unavailable marks an
                    # exited/removed group (e.g. left WeCom group) rather than a systemic outage.
                    if not stop_enrich and ok_count > 0 and profile_unavail_items:
                        rechecked: dict[str, tuple[str, dict] | None] = {}
                        for gid, raw, ver in profile_unavail_items:
                            try:
                                detail = await wx.group(gid)
                            except WeChatError as e:
                                if e.status == 404 or e.code in (
                                    "not_found", "group_contact_unavailable", "profile_unavailable",
                                ):
                                    self._put_group_meta_cache(gid, None, ver, time.monotonic())
                                    rechecked[gid] = None
                                else:
                                    retry_targets.append((gid, ver))
                                continue
                            if isinstance(detail, dict):
                                merged = _merge_group_meta(raw, detail)
                                if (
                                    merged.get("isInGroup") is False
                                    or merged.get("deleted") is True
                                    or (self_id and await self._is_self_absent_from_group(gid, self_id))
                                ):
                                    self._put_group_meta_cache(gid, None, ver, time.monotonic())
                                    rechecked[gid] = None
                                else:
                                    self._put_group_meta_cache(gid, _extract_group_meta(detail), ver, time.monotonic())
                                    rechecked[gid] = (gid, merged)
                        if rechecked:
                            fetched_groups = [
                                (rechecked[entry[0]] if (entry is not None and entry[0] in rechecked) else entry)
                                for entry in fetched_groups
                            ]
                    if stop_enrich:
                        summary_groups = True
                        bg_enrich_targets = aborted_targets + retry_targets
                    elif retry_targets:
                        bg_enrich_targets = retry_targets
                    enriched_groups = resolved_groups + fetched_groups
                else:
                    enriched_groups = resolved_groups

                build_args = (
                    self_id,
                    raw_friends,
                    raw_oa,
                    raw_threads,
                    extra_wecom,
                    enriched_groups,
                    all_labels,
                    labels_refresh_pending,
                    pending_reqs,
                    thread_prefs,
                    group_folded,
                    group_muted,
                )
                raw_total = len(raw_friends) + len(raw_oa) + len(extra_wecom) + len(enriched_groups)
                if raw_total >= _DIRECTORY_OFFLOAD_THRESHOLD:
                    snap_out, seed_candidates = await asyncio.to_thread(_build_directory_snapshot_sync, *build_args)
                else:
                    snap_out, seed_candidates = _build_directory_snapshot_sync(*build_args)
                snap_out["summaryGroups"] = summary_groups

                if preview:
                    return snap_out

                if seed_candidates:
                    dest_for = self._build_dest_lookup()
                    hot_seeds: list[tuple[str, dict]] = []
                    cold_seeds: list[tuple[str, dict]] = []
                    for cid, rec in seed_candidates:
                        if cid in self._contact_cache or cid in thread_prefs or dest_for(cid) is not None:
                            hot_seeds.append((cid, rec))
                        else:
                            cold_seeds.append((cid, rec))
                    for cid, rec in hot_seeds:
                        self._seed_contact_cache(cid, rec, only_complete=True, preserve_existing=True)
                    for cid, rec in cold_seeds:
                        if len(self._contact_cache) >= _CONTACT_CACHE_MAX:
                            break
                        self._seed_contact_cache(cid, rec, only_complete=True, preserve_existing=True)

                self._directory_prewarm_failures = 0
                self._directory_prewarm_backoff_until = 0.0
                self._directory_dirty = False
                self._directory_snapshot_allowed = snap_out["allowedUids"]
                self._directory_cache = (snap_out, time.monotonic())
                if identity and identity == self._directory_identity():
                    await self._save_group_meta_snapshot(identity)
                    await self._save_directory_snapshot(identity, snap_out)
                    if bg_enrich_targets or bg_recheck_targets:
                        seen_bg: set[str] = set()
                        combined_bg: list[tuple[str, str]] = []
                        for gid, ver in (*bg_enrich_targets, *bg_recheck_targets):
                            if gid not in seen_bg:
                                seen_bg.add(gid)
                                combined_bg.append((gid, ver))
                        self._schedule_bg_group_meta_enrich(
                            identity, combined_bg, force_recheck=bool(bg_recheck_targets),
                        )
                return snap_out

            if preview:
                return await _fetch()
            task = asyncio.create_task(_fetch())
            self._directory_inflight = task

            def _cleanup(t: asyncio.Task) -> None:
                if self._directory_inflight is t:
                    self._directory_inflight = None
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def _progressive_directory(self, eid: str, ticket: str, *, polling: bool = False) -> dict:
        """Keep every HTTP request short for large accounts: fast complete on small ones, preview+poll on large."""
        now = time.monotonic()
        if not self._directory_dirty and self._directory_cache is not None:
            snap_c, ts_c = self._directory_cache
            if (now - ts_c) < _DIRECTORY_CACHE_TTL:
                enriching = (
                    self._group_meta_enrich_task is not None
                    and not self._group_meta_enrich_task.done()
                )
                if (
                    ((now - ts_c) >= _DIRECTORY_CACHE_SOFT_TTL or (snap_c.get("summaryGroups") and not enriching))
                    and self._directory_inflight is None
                    and now >= self._directory_prewarm_backoff_until
                ):
                    self._spawn(self._refresh_directory_bg())
                return self._materialize_directory_state(snap_c, eid, ticket)

        job = self._directory_job
        if job is not None and job.done() and not polling:
            if (
                job.cancelled()
                or job.exception() is not None
                or self._directory_dirty
                or self._directory_cache is None
                or (now - self._directory_cache[1]) >= _DIRECTORY_CACHE_TTL
            ):
                self._directory_job = None
                job = None

        if job is None:
            self._directory_preview = None
            identity = self._directory_identity()
            if identity:
                await self._ensure_group_meta_loaded(identity)
            disk_loaded = await self._load_directory_snapshot(identity) if identity else None
            if disk_loaded is not None:
                disk_snap, disk_age = disk_loaded
                if (
                    not self._directory_dirty
                    and not disk_snap.get("summaryGroups")
                    and disk_age < _DIRECTORY_DISK_FRESH_TTL
                ):
                    self._directory_cache = (disk_snap, max(0.0, time.monotonic() - disk_age))
                    return self._materialize_directory_state(disk_snap, eid, ticket)
                self._directory_preview = disk_snap

            job = asyncio.create_task(self._fetch_directory_raw())
            self._directory_job = job

            def _consume(t: asyncio.Task) -> None:
                if not t.cancelled():
                    t.exception()

            job.add_done_callback(_consume)

        if not job.done():
            await asyncio.wait([job], timeout=_DIRECTORY_POLL_WAIT if polling else _DIRECTORY_FIRST_WAIT)

        def _finish_job() -> dict:
            preview = self._directory_preview
            if preview is None and self._directory_cache is not None:
                preview = self._directory_cache[0]
            if self._directory_job is job:
                self._directory_job = None
                self._directory_preview = None
            try:
                snap = job.result()
            except WeChatError as exc:
                if exc.code in _DIRECTORY_TRANSIENT_PREWARM_CODES:
                    self._note_directory_prewarm_transient_error(exc.code)
                if not polling and preview is not None and _can_fallback_to_stale(exc):
                    log.info("Directory refresh deferred (%s); serving stale snapshot fallback", exc.code)
                    return {
                        **self._materialize_directory_state(preview, eid, ticket),
                        "pending": False,
                        "stale": True,
                        "staleError": friendly(exc.code) if exc.code != _api_error(exc) else _api_error(exc),
                    }
                raise
            return self._materialize_directory_state(snap, eid, ticket)

        if job.done():
            return _finish_job()

        if not polling:
            if self._directory_preview is None:
                try:
                    self._directory_preview = await asyncio.wait_for(
                        self._fetch_directory_raw(preview=True),
                        timeout=_DIRECTORY_PREVIEW_WAIT,
                    )
                except (WeChatError, asyncio.TimeoutError):
                    pass
                if job.done():
                    return _finish_job()
            if self._directory_preview is not None:
                return {
                    **self._materialize_directory_state(self._directory_preview, eid, ticket),
                    "pending": True,
                    "preview": True,
                }
        return {"pending": True}

    def _materialize_directory_state(
        self,
        snap: dict,
        eid: str,
        ticket: str,
        *,
        avatar_refresh_gen: int = 0,
    ) -> dict:
        """Stamp fresh per-request ticket avatar URLs and live `hasChat` flags onto a cached snapshot."""
        snap = self._filter_known_left_groups(snap)
        allowed = snap.get("allowedUids")
        if allowed:
            self._directory_snapshot_allowed = allowed
        dest_for = self._build_dest_lookup()
        t_q = quote(ticket, safe="")
        av_prefix = f"{self.prefix}/directory/{quote(eid)}/avatar/"

        def _stamp(items: list[dict], *, allow_refresh: bool = False) -> list[dict]:
            out: list[dict] = []
            for it in items:
                cid = it["id"]
                row = dict(it)
                av_url = self._append_avatar_ver(
                    f"{av_prefix}{quote(cid, safe='')}?ticket={t_q}",
                    cid,
                )
                if allow_refresh and avatar_refresh_gen > 0 and not is_group_id(cid):
                    av_url = f"{av_url}&rg={avatar_refresh_gen}"
                row["avatarUrl"] = av_url
                row["hasChat"] = dest_for(cid) is not None
                out.append(row)
            return out

        want_refresh = avatar_refresh_gen > 0
        summary_groups = bool(snap.get("summaryGroups"))
        groups_enriching = bool(
            summary_groups
            and self._group_meta_enrich_task is not None
            and not self._group_meta_enrich_task.done()
        )
        return {
            "friends": _stamp(snap["friends"], allow_refresh=want_refresh),
            "groups": _stamp(snap["groups"], allow_refresh=False),
            "summaryGroups": summary_groups,
            "groupsEnriching": groups_enriching,
            "labels": [dict(lb) for lb in snap["labels"]],
            "labelsRefreshPending": snap["labelsRefreshPending"],
            "officialAccounts": _stamp(snap["officialAccounts"], allow_refresh=want_refresh),
            "wecom": _stamp(snap["wecom"], allow_refresh=want_refresh),
            "blocked": _stamp(snap.get("blocked") or [], allow_refresh=want_refresh),
            "counts": dict(snap["counts"]),
        }

    async def _build_directory_state(
        self,
        eid: str,
        ticket: str,
        *,
        force: bool = False,
        refresh_groups: bool = False,
        avatar_refresh_gen: int = 0,
    ) -> dict:
        snap = await self._fetch_directory_raw(force=force, refresh_groups=refresh_groups)
        return self._materialize_directory_state(snap, eid, ticket, avatar_refresh_gen=avatar_refresh_gen)

    # ------------------------------------------------------------------ HTTP endpoints
    async def _directory_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        if self._resolve_directory_entry(eid) is None:
            return web.Response(status=404, text="not found")
        t = request.query.get("ticket", "")
        if not verify_handoff_ticket(t, f"d:{eid}", self.bridge.cfg.telegram.bot_token):
            return web.Response(status=403, text="forbidden")
        if not self._is_directory_uid_allowed(eid, uid):
            return web.Response(status=403, text="forbidden")
        rg = (request.query.get("rg") or "").strip()
        want_refresh = (
            rg.isdigit()
            and self._dir_avatar_refresh_gen > 0
            and int(rg) == self._dir_avatar_refresh_gen
            and time.monotonic() < self._dir_avatar_refresh_until
            and not is_group_id(uid)
            and uid not in self._dir_avatar_refreshed
            and len(self._dir_avatar_refreshed) < _DIR_AVATAR_REFRESH_MAX
        )
        if want_refresh:
            self._dir_avatar_refreshed.add(uid)
            got = await self._get_history_avatar(uid, force_refresh=True)
        else:
            got = await self._get_history_avatar(uid, cache_only=True)
        if got is None:
            return web.Response(status=204, headers={"Cache-Control": "no-store"})
        raw, content_type = got
        return cached_binary_response(
            request, raw, content_type, cache_control="private, max-age=1800",
        )

    async def _directory_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        resolved = self._resolve_directory_entry(eid)
        if resolved is None:
            return web.json_response({"error": "通讯录链接无效或已过期"}, status=404)
        body, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp

        init_data = str(body.get("initData") or "")
        ticket_in = str(body.get("ticket") or "")
        sig_in = str(body.get("sig") or "")
        err = self._authorize_directory(eid, init_data=init_data, ticket=ticket_in, sig=sig_in)
        if err:
            return web.json_response({"error": err}, status=403)

        if not self.bridge.wx_ready:
            return web.json_response({"error": "微信尚未登录，请先在机器人私聊完成登录"}, status=503)

        self._mark_directory_used()
        action = str(body.get("action") or "get").strip()
        if action == "sync_contacts":
            ticket = make_handoff_ticket(f"d:{eid}", self.bridge.cfg.telegram.bot_token, now=time.time())
        else:
            ticket = self._stable_directory_ticket(eid, ticket_in)
        use_signed = should_sign_inapp_nav(init_data, sig_in, self.bridge.cfg.telegram.bot_token)

        try:
            if action == "get":
                refresh = bool(body.get("refresh"))
                if body.get("progressive") and not refresh:
                    state = await self._progressive_directory(eid, ticket, polling=bool(body.get("poll")))
                else:
                    state = await self._build_directory_state(
                        eid, ticket, force=refresh, refresh_groups=refresh,
                    )
                return await self._directory_json_response(request, {"ticket": ticket, **state})

            if action == "requests":
                reqs, pending = await self._build_requests_list(eid, ticket)
                return web.json_response({"ticket": ticket, "requests": reqs, "pendingRequests": pending})

            if action == "accept_request":
                rid = str(body.get("requestId") or "").strip()
                mode = "chats_only" if body.get("chatsOnly") else "plain"
                if not rid:
                    return web.json_response({"error": "好友请求 ID 无效"}, status=400)
                req = await self.bridge.wx.contact_request(rid)
                if not req.get("actionable") or req.get("state") == "contact":
                    reqs, pending = await self._build_requests_list(eid, ticket)
                    return web.json_response({
                        "ticket": ticket,
                        "requests": reqs,
                        "pendingRequests": pending,
                        "message": "对方已经是你的微信好友或请求已处理",
                    })
                version = str(req.get("version") or "")
                peer = str(req.get("peerId") or "").strip()
                if mode == "chats_only" and _is_openim(peer):
                    return web.json_response({"error": friendly("wecom_privacy_unsupported")}, status=400)
                privacy = CHATS_ONLY if mode == "chats_only" else None
                key = f"dir-fr-accept-{_digest(rid, version)}-{mode}"
                op = await self.bridge.wx.accept_contact_request(rid, version, key, privacy)
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"通过好友请求失败：{op_error(op)}"}, status=502)
                self.invalidate_directory()
                reqs, pending = await self._build_requests_list(eid, ticket)
                state = await self._build_directory_state(eid, ticket, force=True)
                return await self._directory_json_response(request, {
                    "ticket": ticket,
                    **state,
                    "requests": reqs,
                    "pendingRequests": pending,
                    "message": "已通过好友请求（仅聊天）" if mode == "chats_only" else "已通过好友请求",
                })

            if action == "delete_request":
                rid = str(body.get("requestId") or "").strip()
                if not rid:
                    return web.json_response({"error": "好友请求 ID 无效"}, status=400)
                req = await self.bridge.wx.contact_request(rid)
                version = str(req.get("version") or "")
                key = f"dir-fr-del-{_digest(rid, version)}"
                op = await self.bridge.wx.delete_contact_request(rid, version, key)
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"删除记录失败：{op_error(op)}"}, status=502)
                self.invalidate_directory()
                reqs, pending = await self._build_requests_list(eid, ticket)
                return web.json_response({
                    "ticket": ticket,
                    "requests": reqs,
                    "pendingRequests": pending,
                    "message": "已删除本地好友请求记录",
                })

            if action == "discover":
                query = str(body.get("query") or "").strip()
                group_id = str(body.get("groupId") or "").strip() or None
                if not query:
                    return web.json_response({"error": "请输入要搜索的微信号"}, status=400)
                res = await self.bridge._discover_contact_with_context(query, group_id=group_id)
                req = res.get("request") if isinstance(res.get("request"), dict) else None
                cid = str(res.get("contactId") or "").strip()
                ref = str(res.get("recipientRef") or "").strip()
                if cid:
                    self._note_directory_allowed_avatars(eid, {cid})
                peer_id = str((req or {}).get("peerId") or cid or "").strip()
                if peer_id:
                    self._note_directory_allowed_avatars(eid, {peer_id})
                name = str(
                    res.get("displayName")
                    or (req or {}).get("displayName")
                    or query
                ).strip()
                source = str(
                    res.get("source")
                    or ("wecom" if (_is_openim(query) or _is_openim(cid) or _is_openim(peer_id)) else "wechat")
                ).strip() or "wechat"
                is_wecom = source == "wecom"
                return web.json_response({
                    "ticket": ticket,
                    "result": {
                        "query": query,
                        "displayName": name,
                        "displayNameRendered": replace_wx_emojis(name),
                        "contactId": cid,
                        "recipientRef": ref,
                        "source": source,
                        "isWecom": is_wecom,
                        "request": {
                            "id": str(req.get("id") or ""),
                            "peerId": str(req.get("peerId") or ""),
                            "isWecom": _is_openim(str(req.get("peerId") or "")),
                            "direction": str(req.get("direction") or ""),
                            "state": str(req.get("state") or ""),
                            "actionable": bool(req.get("actionable")),
                            "message": one_line(req.get("message"), 160),
                            "when": ago(req.get("updatedAt")),
                        } if req else None,
                        "avatarUrl": self._directory_avatar_url(eid, peer_id, ticket) if peer_id else "",
                    },
                })

            if action == "send_request":
                ref = str(body.get("recipientRef") or "").strip()
                greeting = str(body.get("greeting") or "").strip()
                chats_only = bool(body.get("chatsOnly"))
                is_wecom = bool(body.get("isWecom")) or str(body.get("source") or "").strip() == "wecom"
                if not ref:
                    return web.json_response({"error": "搜索结果已过期，请重新搜索微信号"}, status=400)
                if chats_only and is_wecom:
                    return web.json_response({"error": friendly("wecom_privacy_unsupported")}, status=400)
                if len(greeting) > 300:
                    return web.json_response({"error": "验证消息过长（最多 300 字）"}, status=400)
                mode = "chats_only" if chats_only else "plain"
                key = f"dir-fr-send-{_digest(ref)}-{mode}"
                op = await self.bridge.wx.send_contact_request(
                    ref, greeting, key, CHATS_ONLY if chats_only else None,
                )
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"发送好友请求失败：{op_error(op)}"}, status=502)
                self.invalidate_directory()
                reqs, pending = await self._build_requests_list(eid, ticket)
                result = op.get("result") if isinstance(op.get("result"), dict) else {}
                wecom_outcome = str(result.get("wecomOutcome") or "").strip()
                if wecom_outcome == "added":
                    state = await self._build_directory_state(eid, ticket, force=True)
                    return await self._directory_json_response(request, {
                        "ticket": ticket,
                        **state,
                        "requests": reqs,
                        "pendingRequests": pending,
                        "wecomOutcome": "added",
                        "addedContactId": str(result.get("contactId") or result.get("peerId") or "").strip(),
                        "message": "已直接添加为企业微信联系人",
                    })
                resp = {
                    "ticket": ticket,
                    "requests": reqs,
                    "pendingRequests": pending,
                    "message": "已发送好友请求（仅聊天）" if chats_only else "已发送好友请求",
                }
                if wecom_outcome:
                    resp["wecomOutcome"] = wecom_outcome
                return web.json_response(resp)

            if action == "create_group":
                raw_ids = body.get("members")
                if not isinstance(raw_ids, list):
                    return web.json_response({"error": "请选择至少 2 位微信好友"}, status=400)
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                members: list[str] = []
                seen: set[str] = set()
                for item in raw_ids:
                    u = str(item or "").strip()
                    if not u or u in seen or u == self_id or is_group_id(u) or u in _DIR_SYSTEM_IDS:
                        continue
                    seen.add(u)
                    members.append(u)
                if len(members) < 2:
                    return web.json_response({"error": "新建群聊至少需要选择 2 位微信好友"}, status=400)
                if len(members) > PICK_MAX:
                    return web.json_response({"error": f"单次最多选择 {PICK_MAX} 位好友"}, status=400)
                name = " ".join(str(body.get("name") or "").split())
                if name and len(name.encode("utf-8")) > NAME_MAX_BYTES:
                    return web.json_response({"error": "群聊名称过长，请精简后再试"}, status=400)
                key = f"dir-gp-create-{secrets.token_hex(8)}"
                op = await self.bridge.wx.create_group(members, name or None, key)
                status, detail = op_outcome(op)
                if status != "ok":
                    return web.json_response({"error": f"新建群聊失败：{detail}"}, status=502)
                res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
                new_room = str(res_obj.get("roomId") or res_obj.get("groupId") or res_obj.get("id") or "").strip()
                self.invalidate_directory()
                state = await self._build_directory_state(eid, ticket, force=True)
                group_url = self._build_group_inapp_url(new_room, signed=use_signed) if is_group_id(new_room) else ""
                return await self._directory_json_response(request, {
                    "ticket": ticket,
                    **state,
                    "groupId": new_room,
                    "groupPageUrl": group_url,
                    "message": "已创建微信群聊",
                })

            if action == "label_create":
                name, v_err = validate_label_name(str(body.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400)
                op = await self.bridge.wx.create_contact_label(name)
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"新建标签失败：{op_error(op)}"}, status=502)
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                created_id = res.get("id")
                self.invalidate_labels()
                state = await self._build_directory_state(eid, ticket, force=True)
                return await self._directory_json_response(request, {
                    "ticket": ticket,
                    **state,
                    "createdLabelId": int(created_id) if created_id is not None else None,
                    "message": "标签已存在" if res.get("reused") else "已新建标签",
                })

            if action == "label_rename":
                try:
                    lid = int(body.get("id"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400)
                name, v_err = validate_label_name(str(body.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400)
                op = await self.bridge.wx.rename_contact_label(lid, name)
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"重命名标签失败：{op_error(op)}"}, status=502)
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await self._build_directory_state(eid, ticket, force=True)
                return await self._directory_json_response(request, {"ticket": ticket, **state, "message": "已重命名标签"})

            if action == "label_delete":
                try:
                    lid = int(body.get("id"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400)
                op = await self.bridge.wx.delete_contact_label(lid)
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"删除标签失败：{op_error(op)}"}, status=502)
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await self._build_directory_state(eid, ticket, force=True)
                return await self._directory_json_response(request, {"ticket": ticket, **state, "message": "已删除标签"})

            if action == "label_refresh":
                op = await self.bridge.wx.refresh_contact_labels()
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"刷新标签失败：{op_error(op)}"}, status=502)
                self.invalidate_labels()
                state = await self._build_directory_state(eid, ticket, force=True)
                return await self._directory_json_response(request, {"ticket": ticket, **state, "message": "已从微信刷新标签"})

            if action == "label_set_members":
                try:
                    lid = int(body.get("labelId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400)
                add_ids = [str(u).strip() for u in (body.get("addIds") or []) if str(u or "").strip()]
                rm_ids = [str(u).strip() for u in (body.get("removeIds") or []) if str(u or "").strip()]
                ops_list: list[tuple[str, bool]] = [(u, True) for u in dict.fromkeys(add_ids)] + [
                    (u, False) for u in dict.fromkeys(rm_ids) if u not in set(add_ids)
                ]
                if not ops_list:
                    state = await self._build_directory_state(eid, ticket)
                    return await self._directory_json_response(request, {"ticket": ticket, **state, "message": "成员没有变化"})
                if len(ops_list) > _LABEL_BATCH_MAX:
                    return web.json_response({"error": f"单次最多调整 {_LABEL_BATCH_MAX} 位好友的标签"}, status=400)

                sem = asyncio.Semaphore(4)

                async def _apply_label_member(uid: str, want_in: bool) -> bool:
                    if is_group_id(uid) or _is_openim(uid):
                        return False
                    async with sem:
                        try:
                            c = await self.bridge.wx.contact(uid)
                            for attempt in range(2):
                                ver = str(c.get("privacyVersion") or "")
                                if not ver:
                                    return False
                                cur = _extract_label_ids(c)
                                if want_in and lid not in cur:
                                    desired = [*cur, lid]
                                elif not want_in and lid in cur:
                                    desired = [x for x in cur if x != lid]
                                else:
                                    return True
                                try:
                                    op = await self.bridge.wx.set_contact_labels(
                                        uid, desired, ver, f"dir-lb-{secrets.token_hex(6)}",
                                    )
                                    return op.get("state") in OP_OK
                                except WeChatError as e:
                                    if e.code == "stale_contact_privacy" and attempt == 0:
                                        c = await self.bridge.wx.contact(uid)
                                        continue
                                    return False
                        except WeChatError:
                            return False
                    return False

                results = await asyncio.gather(*(_apply_label_member(uid, want_in) for uid, want_in in ops_list))
                ok_cnt = sum(1 for ok in results if ok)
                fail_cnt = len(results) - ok_cnt

                for uid, _ in ops_list:
                    self.invalidate_contact(uid)
                self.invalidate_directory()
                state = await self._build_directory_state(eid, ticket, force=True)
                msg = (
                    f"已更新 {ok_cnt} 位好友的标签（{fail_cnt} 位未能修改）"
                    if fail_cnt else f"已更新 {ok_cnt} 位好友的标签"
                )
                return await self._directory_json_response(request, {"ticket": ticket, **state, "message": msg})

            if action == "sync_contacts":
                op = await self.bridge.wx.sync_contacts()
                if op.get("state") not in OP_OK:
                    return web.json_response({"error": f"同步通讯录失败：{op_error(op)}"}, status=502)
                result = op.get("result") if isinstance(op.get("result"), dict) else {}
                self.bridge._contact_name_cache.clear()
                self.bridge.names.clear()
                self.invalidate_all_caches(keep_group_meta=True)
                self._dir_avatar_refresh_gen += 1
                self._dir_avatar_refresh_until = time.monotonic() + _DIR_AVATAR_REFRESH_WINDOW
                self._dir_avatar_refreshed.clear()
                state = await self._build_directory_state(
                    eid, ticket, force=True, refresh_groups=True,
                    avatar_refresh_gen=self._dir_avatar_refresh_gen,
                )
                complete = bool(result.get("complete") or not result.get("resumeAvailable"))
                msg = "已从微信同步通讯录" if complete else "已同步一批联系人，可再次点击刷新继续同步"
                return await self._directory_json_response(
                    request, {"ticket": ticket, **state, "complete": complete, "message": msg},
                )

            if action == "open_contact":
                uid = str(body.get("uid") or "").strip()
                if not uid or is_group_id(uid):
                    return web.json_response({"error": "联系人 ID 无效"}, status=400)
                if uid == str(getattr(self.bridge, "_self_wxid", "") or "").strip():
                    return web.json_response({"error": "不能查看自己的好友资料页"}, status=400)
                if not self._is_directory_uid_allowed(eid, uid):
                    return web.json_response({"error": "无权打开该联系人"}, status=403)
                page_url = self._build_contact_inapp_url(uid, signed=use_signed)
                if not page_url:
                    return web.json_response({"error": "暂时无法生成好友资料链接"}, status=500)
                self._spawn(self.prewarm_contact(uid, with_avatar=True))
                return web.json_response({"ticket": ticket, "pageUrl": page_url})

            if action == "open_group":
                room = str(body.get("room") or "").strip()
                if not room or not is_group_id(room):
                    return web.json_response({"error": "群聊 ID 无效"}, status=400)
                if not self._is_directory_uid_allowed(eid, room):
                    return web.json_response({"error": "无权打开该群聊"}, status=403)
                page_url = self._build_group_inapp_url(room, signed=use_signed)
                if not page_url:
                    return web.json_response({"error": "暂时无法生成群聊管理链接"}, status=500)
                self._spawn(self.prewarm_group(room))
                return web.json_response({"ticket": ticket, "pageUrl": page_url})

            if action == "open_chat":
                wx_id = str(body.get("wxId") or "").strip()
                if not wx_id:
                    return web.json_response({"error": "会话 ID 无效"}, status=400)
                if not self._is_directory_uid_allowed(eid, wx_id):
                    return web.json_response({"error": "无权打开该会话"}, status=403)
                existed = self.bridge._dest_for_thread(wx_id) is not None
                if not existed:
                    try:
                        thread = await self.bridge.wx.thread(wx_id)
                    except WeChatError:
                        fallback_name = str(body.get("name") or "").strip() or wx_id
                        thread = {
                            "id": wx_id,
                            "kind": "group" if is_group_id(wx_id) else "direct",
                            "displayName": fallback_name,
                        }
                        if _is_official_account(wx_id):
                            thread["classification"] = {"category": "business"}
                    chat = await self.bridge.ensure_chat(thread)
                    if chat is None:
                        if getattr(self.bridge, "_needs_manual_group_bind", lambda _t: False)(thread):
                            owner_id = self.bridge.owner_id
                            title_hint = self.bridge._title(await self.bridge._named_thread(thread))
                            if owner_id is not None:
                                bind_text = (
                                    f"➕ <b>为「{_esc(title_hint)}」绑定 Telegram 群</b>\n<code>{_esc(wx_id)}</code>\n\n"
                                    "请点击下方按钮新建或选择一个 Telegram 群（选定后会自动改群名并同步微信头像）："
                                )
                                await self.bridge.bot.send_message(
                                    owner_id,
                                    bind_text,
                                    parse_mode="html",
                                    buttons=self.bridge._bind_group_buttons(wx_id, title_hint),
                                )
                                await self.bridge._prompt_request_chat(owner_id, wx_id, title_hint, thread)
                            return web.json_response({
                                "ticket": ticket,
                                "needsBind": True,
                                "message": "已把建群/绑群按钮发到机器人私聊，请返回私聊选择群组",
                            })
                        noun = self.bridge._thread_noun(wx_id, thread)
                        return web.json_response({"error": f"暂时无法自动建立 Telegram {noun}"}, status=502)
                jump = await self.bridge._chat_jump_url(wx_id)
                noun = self.bridge._thread_noun(wx_id)
                title = self.bridge._link_title(wx_id) or str(body.get("name") or wx_id)
                return web.json_response({
                    "ticket": ticket,
                    "chatUrl": jump or "",
                    "existed": existed,
                    "title": title,
                    "message": (
                        f"已打开 {title}" if jump
                        else f"已建立 Telegram {noun}「{title}」，请在 Telegram 聊天列表中打开"
                    ),
                })

            return web.json_response({"error": f"不支持的操作：{action}"}, status=400)
        except WeChatError as e:
            status = 403 if e.status == 403 else (404 if e.status == 404 else 502)
            msg = friendly(e.code) if e.code != _api_error(e) else _api_error(e)
            return web.json_response({"error": msg}, status=status)
