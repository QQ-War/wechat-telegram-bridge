"""WeChat official mmregioncode dataset loader and Chinese region localization helpers.

Data source: official WeChat Android APK `assets/regioncode/mmregioncode_{zh_CN,en}.txt`
packed into `bridge/web/regions.json`. Index is built lazily on first lookup and can be
evicted by `clear_region_cache()` when the WebApp is idle.
"""
from __future__ import annotations

import json
import re
import threading
from typing import Any

from .web import load_bytes

_COMMA_SPLIT_RE = re.compile(r"[,，]")

_COUNTRY_ALIASES: dict[str, str] = {
    "china": "cn",
    "china mainland": "cn",
    "mainland china": "cn",
    "china's mainland": "cn",
    "中国": "cn",
    "中国大陆": "cn",
    "hong kong": "hk",
    "hongkong": "hk",
    "hong kong, china": "hk",
    "香港": "hk",
    "中国香港": "hk",
    "macao": "mo",
    "macau": "mo",
    "macao, china": "mo",
    "澳门": "mo",
    "中国澳门": "mo",
    "taiwan": "tw",
    "taiwan, china": "tw",
    "台湾": "tw",
    "中国台湾": "tw",
    "usa": "us",
    "u.s.": "us",
    "u.s.a.": "us",
    "uk": "gb",
    "u.k.": "gb",
}

_CN_PROVINCE_ALIASES: dict[str, str] = {
    "neimenggu": "inner mongolia",
    "nei menggu": "inner mongolia",
    "xizang": "tibet",
}

_SAR_CODES = frozenset({"hk", "mo", "tw"})


class _RegionNode:
    __slots__ = ("code", "zh", "en", "children", "alias")

    def __init__(self, code: str, zh: str, en: str) -> None:
        self.code = code
        self.zh = zh
        self.en = en
        self.children: dict[str, _RegionNode] = {}
        self.alias: dict[str, _RegionNode] = {}

    def lookup_child(self, raw: str, *, extra_aliases: dict[str, str] | None = None) -> _RegionNode | None:
        key = raw.casefold()
        if extra_aliases and key in extra_aliases:
            key = extra_aliases[key]
        return self.children.get(key) or self.alias.get(key)


class _RegionIndex:
    __slots__ = ("countries", "country_alias", "flat_zh", "prov_index")

    def __init__(self, tree: list[list[Any]]) -> None:
        self.countries: dict[str, _RegionNode] = {}
        self.country_alias: dict[str, _RegionNode] = {}
        # Unambiguous flat English/code name -> Chinese label (for legacy flat strings)
        self.flat_zh: dict[str, str] = {}
        # Level-2 province/state name -> list of (country_node, prov_node)
        self.prov_index: dict[str, list[tuple[_RegionNode, _RegionNode]]] = {}

        lvl1_names: dict[str, str | None] = {}
        lvl2_names: dict[str, str | None] = {}
        lvl3_names: dict[str, str | None] = {}

        def _record_flat(bucket: dict[str, str | None], key: str, zh: str) -> None:
            k = key.casefold()
            if not k:
                return
            existing = bucket.get(k, "")
            if existing == "":
                bucket[k] = zh
            elif existing is not None and existing != zh:
                bucket[k] = None  # ambiguous across distinct Chinese labels

        def _parse_node(raw_node: list[Any]) -> _RegionNode:
            code = str(raw_node[0])
            zh = str(raw_node[1])
            en = code
            raw_kids: list[list[Any]] = []
            for extra in raw_node[2:]:
                if isinstance(extra, str):
                    en = extra
                elif isinstance(extra, list):
                    raw_kids = extra
            node = _RegionNode(code, zh, en)
            for child_raw in raw_kids:
                child = _parse_node(child_raw)
                ck = child.code.casefold()
                node.children[ck] = child
                for ak in (ck, child.en.casefold(), child.zh.casefold()):
                    if ak and ak not in node.alias:
                        node.alias[ak] = child
            return node

        for root_raw in tree:
            c_node = _parse_node(root_raw)
            ck = c_node.code.casefold()
            self.countries[ck] = c_node
            for ak in (ck, c_node.en.casefold(), c_node.zh.casefold()):
                if ak and ak not in self.country_alias:
                    self.country_alias[ak] = c_node
            _record_flat(lvl1_names, c_node.en, c_node.zh)
            # Only allow 2-letter ISO codes in flat lookup if unambiguous (countries have unique codes)
            if len(c_node.code) == 2:
                _record_flat(lvl1_names, c_node.code, c_node.zh)

            for p_node in c_node.children.values():
                for pk in (p_node.code.casefold(), p_node.en.casefold(), p_node.zh.casefold()):
                    if pk:
                        bucket = self.prov_index.setdefault(pk, [])
                        if (c_node, p_node) not in bucket:
                            bucket.append((c_node, p_node))
                _record_flat(lvl2_names, p_node.code, p_node.zh)
                _record_flat(lvl2_names, p_node.en, p_node.zh)
                for city_node in p_node.children.values():
                    _record_flat(lvl3_names, city_node.code, city_node.zh)
                    _record_flat(lvl3_names, city_node.en, city_node.zh)

        for alias_key, target_code in _COUNTRY_ALIASES.items():
            target = self.countries.get(target_code)
            if target is not None:
                self.country_alias.setdefault(alias_key, target)
                _record_flat(lvl1_names, alias_key, target.zh)

        # Merge flat_zh with priority: level 1 > level 2 > level 3 (skip ambiguous None entries)
        for bucket in (lvl3_names, lvl2_names, lvl1_names):
            for k, val in bucket.items():
                if val is not None:
                    self.flat_zh[k] = val
                else:
                    self.flat_zh.pop(k, None)

    def lookup_country(self, raw: str) -> _RegionNode | None:
        key = raw.casefold()
        if key in _COUNTRY_ALIASES:
            key = _COUNTRY_ALIASES[key]
        return self.countries.get(key) or self.country_alias.get(key)


_INDEX_LOCK = threading.Lock()
_INDEX: _RegionIndex | None = None


def _get_index() -> _RegionIndex:
    global _INDEX
    idx = _INDEX
    if idx is not None:
        return idx
    with _INDEX_LOCK:
        if _INDEX is None:
            tree = json.loads(load_bytes("regions.json"))
            _INDEX = _RegionIndex(tree)
        return _INDEX


def clear_region_cache() -> None:
    """Drop the lazy in-memory region lookup index (called by WebApp idle cache sweeper)."""
    global _INDEX
    with _INDEX_LOCK:
        _INDEX = None


def region_cache_loaded() -> bool:
    """Return True when the in-memory region lookup index is currently populated."""
    return _INDEX is not None


def _clean_part(val: Any) -> str:
    return " ".join(str(val or "").split())


def resolve_region_zh(country: str = "", province: str = "", city: str = "") -> tuple[str, str, str]:
    """Resolve WeChat region `(country, province, city)` codes to Simplified Chinese labels.

    Matches hierarchically against official WeChat `mmregioncode` keys, English display names,
    and Chinese names. Any unrecognized segment is preserved verbatim.
    """
    c_raw = _clean_part(country)
    p_raw = _clean_part(province)
    city_raw = _clean_part(city)
    if not (c_raw or p_raw or city_raw):
        return "", "", ""

    idx = _get_index()
    if c_raw:
        c_node = idx.lookup_country(c_raw)
        if c_node is None:
            return c_raw, p_raw, city_raw

        # Legacy profiles sometimes store Hong Kong / Macao / Taiwan under country="CN"
        if c_node.code == "CN" and p_raw:
            sar_node = idx.lookup_country(p_raw)
            if sar_node is not None and sar_node.code.casefold() in _SAR_CODES:
                zh_sub = ""
                if city_raw:
                    sub = sar_node.lookup_child(city_raw)
                    zh_sub = sub.zh if sub is not None else (
                        "" if city_raw.casefold() in (sar_node.code.casefold(), sar_node.en.casefold(), sar_node.zh.casefold()) else city_raw
                    )
                return sar_node.zh, zh_sub, ""

        zh_c = c_node.zh
        prov_aliases = _CN_PROVINCE_ALIASES if c_node.code == "CN" else None
        if p_raw:
            p_node = c_node.lookup_child(p_raw, extra_aliases=prov_aliases)
            if p_node is None:
                return zh_c, p_raw, city_raw
            zh_p = p_node.zh
            if not city_raw:
                return zh_c, zh_p, ""
            city_node = p_node.lookup_child(city_raw)
            if city_node is not None:
                return zh_c, zh_p, city_node.zh
            if city_raw.casefold() in (p_node.code.casefold(), p_node.en.casefold(), p_node.zh.casefold()):
                return zh_c, zh_p, p_node.zh
            return zh_c, zh_p, city_raw

        if city_raw:
            # 2-level countries (e.g. HK/MO/TW/DE/FR) with district placed in `city` slot
            sub = c_node.lookup_child(city_raw, extra_aliases=prov_aliases)
            if sub is not None:
                return zh_c, sub.zh, ""
            return zh_c, "", city_raw

        return zh_c, "", ""

    # No country provided: try resolving (province, city) under China Mainland first
    cn = idx.countries.get("cn")
    if cn is not None and p_raw:
        p_node = cn.lookup_child(p_raw, extra_aliases=_CN_PROVINCE_ALIASES)
        if p_node is not None:
            zh_p = p_node.zh
            if not city_raw:
                return "", zh_p, ""
            city_node = p_node.lookup_child(city_raw)
            if city_node is not None:
                return "", zh_p, city_node.zh
            if city_raw.casefold() in (p_node.code.casefold(), p_node.en.casefold(), p_node.zh.casefold()):
                return "", zh_p, p_node.zh
            return "", zh_p, city_raw

    # Fallback: resolve unambiguous flat province/city names if country omitted
    zh_p = idx.flat_zh.get(p_raw.casefold(), p_raw) if p_raw else ""
    zh_city = idx.flat_zh.get(city_raw.casefold(), city_raw) if city_raw else ""
    return "", zh_p, zh_city


def format_region_zh(
    region: dict[str, Any] | None,
    *,
    sep: str = " · ",
    omit_cn: bool = False,
) -> str:
    """Format a structured `{country, province, city}` dict as a deduplicated Chinese label."""
    if not isinstance(region, dict):
        return ""
    c_raw = _clean_part(region.get("country"))
    p_raw = _clean_part(region.get("province"))
    city_raw = _clean_part(region.get("city"))
    if not (c_raw or p_raw or city_raw):
        return ""

    zh_c, zh_p, zh_city = resolve_region_zh(c_raw, p_raw, city_raw)
    parts: list[str] = []
    is_cn_mainland = zh_c == "中国大陆"
    if zh_c and (not omit_cn or not is_cn_mainland or not (zh_p or zh_city)):
        parts.append(zh_c)
    for part in (zh_p, zh_city):
        if part and all(part.casefold() != existing.casefold() for existing in parts):
            parts.append(part)
    return sep.join(parts)


def _match_pair_zh(idx: _RegionIndex, parent_raw: str, child_raw: str, *, sep: str = " ") -> str | None:
    """Match a `(parent, child)` pair hierarchically (country+subdivision or province+city)."""
    c_node = idx.lookup_country(parent_raw)
    if c_node is not None:
        sub = c_node.lookup_child(child_raw, extra_aliases=_CN_PROVINCE_ALIASES if c_node.code == "CN" else None)
        if sub is not None:
            return format_region_zh({"country": c_node.code, "province": sub.code}, sep=sep, omit_cn=True)

    # Try CN province + city first
    cn = idx.countries.get("cn")
    if cn is not None:
        p_node = cn.lookup_child(parent_raw, extra_aliases=_CN_PROVINCE_ALIASES)
        if p_node is not None:
            city_node = p_node.lookup_child(child_raw)
            if city_node is not None:
                return format_region_zh(
                    {"country": "CN", "province": p_node.code, "city": city_node.code},
                    sep=sep,
                    omit_cn=True,
                )

    # Try any other country's level-2 + level-3 pair
    candidates = idx.prov_index.get(parent_raw.casefold()) or []
    hits: list[str] = []
    for cand_c, cand_p in candidates:
        city_node = cand_p.lookup_child(child_raw)
        if city_node is not None:
            hits.append(
                format_region_zh(
                    {"country": cand_c.code, "province": cand_p.code, "city": city_node.code},
                    sep=sep,
                    omit_cn=True,
                )
            )
    if len(set(hits)) == 1:
        return hits[0]
    return None


def localize_region_text(text: str, *, sep: str = " ") -> str:
    """Localize a legacy flat region string (e.g. `'Shanghai'`, `'Hangzhou, Zhejiang'`) to Chinese.

    Preserves already-Chinese strings, ambiguous single wire tokens (e.g. `'East'`), and
    unrecognized custom text verbatim.
    """
    s = _clean_part(text)
    if not s:
        return ""
    if not any("a" <= ch.lower() <= "z" for ch in s):
        return s

    idx = _get_index()

    # 1. Comma-separated formats (e.g. "Hangzhou, Zhejiang" or "San Francisco, California, US")
    if "," in s or "，" in s:
        tokens = [t.strip() for t in _COMMA_SPLIT_RE.split(s) if t.strip()]
        if len(tokens) == 3:
            # English order: city, province, country
            c_rev = idx.lookup_country(tokens[2])
            if c_rev is not None:
                return format_region_zh(
                    {"country": tokens[2], "province": tokens[1], "city": tokens[0]},
                    sep=sep,
                    omit_cn=True,
                )
            # Forward order: country, province, city
            c_fwd = idx.lookup_country(tokens[0])
            if c_fwd is not None:
                return format_region_zh(
                    {"country": tokens[0], "province": tokens[1], "city": tokens[2]},
                    sep=sep,
                    omit_cn=True,
                )
        elif len(tokens) == 2:
            # English order: city, province  or  subdivision, country
            hit = _match_pair_zh(idx, tokens[1], tokens[0], sep=sep)
            if hit:
                return hit
            # Forward order: province, city  or  country, subdivision
            hit = _match_pair_zh(idx, tokens[0], tokens[1], sep=sep)
            if hit:
                return hit

    # 2. Exact unambiguous single token match (e.g. "Shanghai", "Tokyo", "Paris", "San Francisco")
    direct = idx.flat_zh.get(s.casefold())
    if direct is not None:
        return direct

    # 3. Space-separated hierarchical formats (e.g. "Guangdong Shenzhen", "US California", "US California San Francisco")
    words = s.split(" ")
    if len(words) >= 2:
        # Try matching a country prefix of 1..min(3, len-1) words
        for split_i in range(1, min(4, len(words))):
            c_prefix = " ".join(words[:split_i])
            c_node = idx.lookup_country(c_prefix)
            if c_node is None:
                continue
            rest_words = words[split_i:]
            rest_full = " ".join(rest_words)
            prov_aliases = _CN_PROVINCE_ALIASES if c_node.code == "CN" else None
            # Whole rest is a province/subdivision (e.g. "US California", "US New York")
            p_node = c_node.lookup_child(rest_full, extra_aliases=prov_aliases)
            if p_node is not None:
                return format_region_zh({"country": c_node.code, "province": p_node.code}, sep=sep, omit_cn=True)
            # Split rest into (province, city)
            for split_j in range(1, len(rest_words)):
                p_part = " ".join(rest_words[:split_j])
                city_part = " ".join(rest_words[split_j:])
                p_node = c_node.lookup_child(p_part, extra_aliases=prov_aliases)
                if p_node is not None:
                    city_node = p_node.lookup_child(city_part)
                    if city_node is not None:
                        return format_region_zh(
                            {"country": c_node.code, "province": p_node.code, "city": city_node.code},
                            sep=sep,
                            omit_cn=True,
                        )
        # Try matching a China province prefix (e.g. "Guangdong Shenzhen", "Inner Mongolia Hohhot")
        for split_i in range(1, min(3, len(words))):
            p_part = " ".join(words[:split_i])
            city_part = " ".join(words[split_i:])
            hit = _match_pair_zh(idx, p_part, city_part, sep=sep)
            if hit:
                return hit

    return s
