"""WGS-84 <-> GCJ-02 coordinate transforms and reverse geocoding for outgoing Telegram locations.

Telegram plain location messages (`MessageMediaGeo` / `MessageMediaGeoLive`) carry only latitude and
longitude, whereas WeChat renders whatever `name` (`poiname`) and `address` (`label`) strings the sender
includes. In addition, Apple Maps (Telegram iOS/macOS) and China road map tiles already emit GCJ-02
coordinates inside Mainland China, so passing them to `agent-wechat` with its default `wgs84` mode would
apply a second ~500-600m shift.

This module:
1. Converts between GCJ-02 and WGS-84 when querying WGS-84 providers (OpenStreetMap Nominatim) vs
   GCJ-02 providers (Tencent Location Service / AutoNavi Amap), leaving points outside GCJ-02 regions untouched.
2. Resolves `(name, address)` with optional Tencent LBS / Amap API keys first, falling back to zero-key
   OpenStreetMap Nominatim with a bounded LRU cache and short timeouts so location sending never stalls.
"""
from __future__ import annotations

import logging
import math
import time
from collections import OrderedDict
from typing import Any

import httpx

log = logging.getLogger("bridge.geocoding")

_KRASOVSKY_A = 6378245.0
_KRASOVSKY_EE = 0.00669342162296594323

NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
TENCENT_GEOCODER_URL = "https://apis.map.qq.com/ws/geocoder/v1/"
AMAP_REGEO_URL = "https://restapi.amap.com/v3/geocode/regeo"
GEOCODER_USER_AGENT = "wechat-telegram-bridge/1.22 (+https://github.com/SpeedupMaster/wechat-telegram-bridge)"

_CHINESE_COUNTRY_CODES = frozenset({"cn", "hk", "mo", "tw"})
_POI_KEYS = (
    "amenity",
    "building",
    "mall",
    "shop",
    "office",
    "tourism",
    "leisure",
    "railway",
    "aeroway",
    "historic",
    "craft",
    "healthcare",
)


def in_gcj02_region(lat: float, lon: float) -> bool:
    """Approximate region where Mainland China / HK / Macau GCJ-02 map datum applies (excludes Taiwan & Korea/Japan)."""
    if not (0.8293 <= lat <= 55.8271 and 72.004 <= lon <= 137.8347):
        return False
    # Exclude Taiwan island & surrounding islets (uses WGS-84)
    if 21.7 <= lat <= 25.4 and 119.8 <= lon <= 122.3:
        return False
    # Exclude Korean Peninsula & Japanese archipelago east of Shandong/East China Sea
    if lat < 39.8 and lon > 123.5:
        return False
    return True


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def _gcj_delta(lat: float, lon: float) -> tuple[float, float]:
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1.0 - _KRASOVSKY_EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_KRASOVSKY_A * (1.0 - _KRASOVSKY_EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_KRASOVSKY_A / sqrtmagic * math.cos(radlat) * math.pi)
    return dlat, dlon


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """Convert WGS-84 `(lat, lon)` to GCJ-02 inside GCJ-02 regions; identity elsewhere."""
    if not in_gcj02_region(lat, lon):
        return lat, lon
    dlat, dlon = _gcj_delta(lat, lon)
    return lat + dlat, lon + dlon


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """Invert GCJ-02 `(lat, lon)` back to WGS-84 (< 0.01m precision via 2-step fixed-point iteration)."""
    if not in_gcj02_region(lat, lon):
        return lat, lon
    w_lat, w_lon = lat, lon
    for _ in range(2):
        dlat, dlon = _gcj_delta(w_lat, w_lon)
        w_lat = lat - dlat
        w_lon = lon - dlon
    return w_lat, w_lon


def _s(val: Any) -> str:
    return " ".join(val.split()) if isinstance(val, str) else ""


def _first_str(mapping: dict[str, Any], *keys: str) -> str:
    for k in keys:
        if val := _s(mapping.get(k)):
            return val
    return ""


def _join_cn_segments(segments: list[str]) -> str:
    kept: list[str] = []
    for seg in segments:
        if not seg:
            continue
        if kept:
            prev = kept[-1]
            if prev == seg or prev.endswith(seg):
                continue
            # Municipality short/full form dedup, e.g. "上海" followed by "上海市" or vice versa
            if len(prev) >= 2 and len(seg) >= 2:
                if seg == prev + "市" or seg == prev + "省":
                    kept[-1] = seg
                    continue
                if prev == seg + "市" or prev == seg + "省":
                    continue
        kept.append(seg)
    return "".join(kept)


def _parse_tencent(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or data.get("status") != 0:
        return None
    res = data.get("result")
    if not isinstance(res, dict):
        return None
    fmt = res.get("formatted_addresses") if isinstance(res.get("formatted_addresses"), dict) else {}
    ref = res.get("address_reference") if isinstance(res.get("address_reference"), dict) else {}
    pois = [p for p in (res.get("pois") or []) if isinstance(p, dict)]

    def _ref_title(key: str) -> str:
        item = ref.get(key)
        return _s(item.get("title")) if isinstance(item, dict) else ""

    full_addr = _s(res.get("address")) or (_s(pois[0].get("address")) if pois else "")
    name = (
        _s(fmt.get("recommend"))
        or (_s(pois[0].get("title")) if pois else "")
        or _ref_title("landmark_l2")
        or _ref_title("landmark_l1")
        or _ref_title("famous_area")
        or _ref_title("street_number")
        or _ref_title("street")
        or _s(fmt.get("rough"))
        or full_addr
    )
    if not name:
        return None
    return name, (full_addr or name)


def _parse_amap(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or str(data.get("status") or "") != "1":
        return None
    regeo = data.get("regeocode")
    if not isinstance(regeo, dict):
        return None
    comp = regeo.get("addressComponent") if isinstance(regeo.get("addressComponent"), dict) else {}
    pois = [p for p in (regeo.get("pois") or []) if isinstance(p, dict)]
    aois = [a for a in (regeo.get("aois") or []) if isinstance(a, dict)]
    sn = comp.get("streetNumber") if isinstance(comp.get("streetNumber"), dict) else {}
    bldg = comp.get("building") if isinstance(comp.get("building"), dict) else {}

    street = _s(sn.get("street"))
    num = _s(sn.get("number"))
    if num and num[0].isdigit() and not num.endswith(("号", "弄", "栋", "座")):
        num = f"{num}号"
    street_num = f"{street}{num}" if (street and num) else street

    fmt_addr = _s(regeo.get("formatted_address"))
    built_addr = _join_cn_segments([
        _s(comp.get("province")),
        _s(comp.get("city")),
        _s(comp.get("district")),
        _s(comp.get("township")),
        street_num,
    ])
    full_addr = fmt_addr or built_addr
    name = (
        (_s(pois[0].get("name")) if pois else "")
        or (_s(aois[0].get("name")) if aois else "")
        or _s(bldg.get("name"))
        or street_num
        or _s(comp.get("township"))
        or _s(comp.get("district"))
        or full_addr
    )
    if not name:
        return None
    return name, (full_addr or name)


def _parse_nominatim(data: Any) -> tuple[str, str] | None:
    if not isinstance(data, dict) or data.get("error"):
        return None
    addr = data.get("address") if isinstance(data.get("address"), dict) else {}
    raw_name = _s(data.get("name"))
    display = _s(data.get("display_name"))
    cc = _s(addr.get("country_code")).lower()

    road = _first_str(addr, "road", "pedestrian", "footway", "street", "residential", "path")
    hnum = _s(addr.get("house_number"))
    poi = raw_name or _first_str(addr, *_POI_KEYS)

    if cc in _CHINESE_COUNTRY_CODES:
        hnum_cn = (
            f"{hnum}号"
            if (hnum and hnum[0].isdigit() and not hnum.endswith(("号", "弄", "栋", "座", "室")))
            else hnum
        )
        road_line = f"{road}{hnum_cn}" if (road and hnum_cn) else (road or hnum_cn)
        prov = _first_str(addr, "state", "province", "region")
        city = _first_str(addr, "city", "municipality", "prefecture", "state_district")
        dist = _first_str(addr, "city_district", "district", "borough", "county")
        # In Chinese sub-provincial cities (e.g. Guangzhou/Shenzhen/Hangzhou), Nominatim often collapses
        # admin_level=5 (广州市) and admin_level=6 (白云区) into `address["city"] = "白云区"`, leaving the
        # prefecture-level `市` only in `display_name`. Recover it so the address reads `广东省广州市白云区...`.
        if city.endswith(("区", "县", "旗")) and not dist:
            dist, city = city, ""
        if not city and display:
            for tok in reversed([p.strip() for p in display.split(",") if p.strip()]):
                if tok.endswith(("市", "自治州", "地区", "盟")) and tok != prov:
                    city = tok
                    break
        sub = _first_str(addr, "suburb", "town", "quarter", "neighbourhood", "village", "hamlet")
        full_addr = _join_cn_segments([prov, city, dist, sub, road_line])
        title = poi or road_line or sub or dist or city or prov or display
        if not title:
            return None
        return title, (full_addr or display or title)

    road_line = f"{hnum} {road}".strip() if (road and hnum) else (road or hnum)
    title = (
        poi
        or road_line
        or _first_str(addr, "neighbourhood", "suburb", "quarter", "village", "town", "city", "state", "country")
        or display
    )
    if not title:
        return None
    sub_addr = display
    if sub_addr.startswith(f"{title}, "):
        sub_addr = sub_addr[len(title) + 2:].strip()
    return title, (sub_addr or title)


class ReverseGeocoder:
    """Async reverse geocoder with Tencent LBS / Amap priority, OSM Nominatim fallback, and LRU caching."""

    def __init__(
        self,
        *,
        tencent_map_key: str = "",
        amap_key: str = "",
        proxy: str = "",
        timeout: float = 3.5,
        cache_size: int = 256,
        cache_ttl: float = 86400.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.tencent_map_key = (tencent_map_key or "").strip()
        self.amap_key = (amap_key or "").strip()
        self._proxy = (proxy or "").strip()
        self._timeout = httpx.Timeout(timeout, connect=min(2.0, timeout))
        self._cache_size = max(1, int(cache_size))
        self._cache_ttl = float(cache_ttl)
        self._transport = transport
        self._direct_http: httpx.AsyncClient | None = None
        self._proxy_http: httpx.AsyncClient | None = None
        self._cache: OrderedDict[tuple[str, float, float], tuple[str, str, float]] = OrderedDict()

    def _get_direct_client(self) -> httpx.AsyncClient:
        if self._direct_http is None:
            self._direct_http = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                trust_env=False,
                transport=self._transport,
                headers={"User-Agent": GEOCODER_USER_AGENT},
            )
        return self._direct_http

    def _get_intl_client(self) -> httpx.AsyncClient:
        if self._transport is not None or not self._proxy:
            return self._get_direct_client()
        if self._proxy_http is None:
            try:
                self._proxy_http = httpx.AsyncClient(
                    proxy=self._proxy,
                    timeout=self._timeout,
                    follow_redirects=True,
                    trust_env=False,
                    headers={"User-Agent": GEOCODER_USER_AGENT},
                )
            except Exception as e:
                log.debug("Falling back to direct HTTP for Nominatim (proxy %r unusable: %s)", self._proxy, e)
                return self._get_direct_client()
        return self._proxy_http

    async def close(self) -> None:
        for client in (self._direct_http, self._proxy_http):
            if client is not None:
                await client.aclose()
        self._direct_http = None
        self._proxy_http = None

    async def _query_tencent(self, gcj_lat: float, gcj_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_direct_client().get(
                TENCENT_GEOCODER_URL,
                params={
                    "location": f"{gcj_lat:.6f},{gcj_lon:.6f}",
                    "get_poi": "1",
                    "key": self.tencent_map_key,
                },
            )
            if resp.status_code != 200:
                log.debug("Tencent reverse geocoder HTTP %s", resp.status_code)
                return None
            return _parse_tencent(resp.json())
        except Exception as e:
            log.debug("Tencent reverse geocoder failed: %s", e)
            return None

    async def _query_amap(self, gcj_lat: float, gcj_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_direct_client().get(
                AMAP_REGEO_URL,
                params={
                    "location": f"{gcj_lon:.6f},{gcj_lat:.6f}",
                    "extensions": "all",
                    "radius": "200",
                    "output": "json",
                    "key": self.amap_key,
                },
            )
            if resp.status_code != 200:
                log.debug("Amap reverse geocoder HTTP %s", resp.status_code)
                return None
            return _parse_amap(resp.json())
        except Exception as e:
            log.debug("Amap reverse geocoder failed: %s", e)
            return None

    async def _query_nominatim(self, wgs_lat: float, wgs_lon: float) -> tuple[str, str] | None:
        try:
            resp = await self._get_intl_client().get(
                NOMINATIM_URL,
                params={
                    "format": "jsonv2",
                    "lat": f"{wgs_lat:.6f}",
                    "lon": f"{wgs_lon:.6f}",
                    "zoom": "18",
                    "addressdetails": "1",
                },
                headers={
                    "User-Agent": GEOCODER_USER_AGENT,
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
            )
            if resp.status_code != 200:
                log.debug("Nominatim reverse geocoder HTTP %s", resp.status_code)
                return None
            return _parse_nominatim(resp.json())
        except Exception as e:
            log.debug("Nominatim reverse geocoder failed: %s", e)
            return None

    async def resolve(
        self,
        lat: float,
        lon: float,
        *,
        coord_system: str = "gcj02",
    ) -> tuple[str, str] | None:
        """Resolve `(name, address)` for `(lat, lon)`, or `None` if all providers fail."""
        if not (math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        cs = "wgs84" if str(coord_system or "").strip().lower() == "wgs84" else "gcj02"
        # ~11m grid cell (±5.5m) absorbs indoor GPS jitter while distinguishing neighboring buildings/shops.
        key = (cs, round(float(lat), 4), round(float(lon), 4))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None:
            c_name, c_addr, c_at = cached
            if now - c_at <= self._cache_ttl:
                self._cache.move_to_end(key)
                return c_name, c_addr
            self._cache.pop(key, None)

        if cs == "gcj02":
            gcj_lat, gcj_lon = float(lat), float(lon)
            wgs_lat, wgs_lon = gcj02_to_wgs84(gcj_lat, gcj_lon)
        else:
            wgs_lat, wgs_lon = float(lat), float(lon)
            gcj_lat, gcj_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)

        result: tuple[str, str] | None = None
        if self.tencent_map_key:
            result = await self._query_tencent(gcj_lat, gcj_lon)
        if result is None and self.amap_key:
            result = await self._query_amap(gcj_lat, gcj_lon)
        if result is None:
            result = await self._query_nominatim(wgs_lat, wgs_lon)

        if result is not None:
            self._cache[key] = (result[0], result[1], now)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)
        return result
