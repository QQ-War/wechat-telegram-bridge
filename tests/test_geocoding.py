"""Tests for coordinate conversions (WGS-84 <-> GCJ-02), reverse geocoding, and location config."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from bridge.config import BridgeConfig, load_config
from bridge.geocoding import (
    ReverseGeocoder,
    gcj02_to_wgs84,
    in_gcj02_region,
    wgs84_to_gcj02,
)


class CoordinateConversionTests(unittest.TestCase):
    def test_guangzhou_baiyun_wanda_shift_and_round_trip(self):
        # User-reported GCJ-02 coordinate at Guangzhou Baiyun Wanda Plaza C-zone
        gcj_lat, gcj_lon = 23.172655, 113.264554
        self.assertTrue(in_gcj02_region(gcj_lat, gcj_lon))

        # Converting GCJ-02 back to WGS-84 must move ~290m north and ~545m west (to ~23.175313, 113.259226),
        # NOT east toward Jinzhongheng Road (113.269887).
        wgs_lat, wgs_lon = gcj02_to_wgs84(gcj_lat, gcj_lon)
        self.assertAlmostEqual(wgs_lat, 23.175313, places=5)
        self.assertAlmostEqual(wgs_lon, 113.259226, places=5)

        # Round-trip WGS-84 -> GCJ-02 recovers the original GCJ-02 point within < 0.1m (~1e-6 deg)
        rt_lat, rt_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)
        self.assertAlmostEqual(rt_lat, gcj_lat, places=6)
        self.assertAlmostEqual(rt_lon, gcj_lon, places=6)

    def test_outside_mainland_china_is_identity(self):
        for name, lat, lon in (
            ("taipei_101", 25.033964, 121.564468),
            ("tokyo_station", 35.681236, 139.767125),
            ("san_francisco", 37.795500, -122.393700),
            ("sydney", -33.856784, 151.215297),
        ):
            with self.subTest(place=name):
                self.assertFalse(in_gcj02_region(lat, lon))
                self.assertEqual(wgs84_to_gcj02(lat, lon), (lat, lon))
                self.assertEqual(gcj02_to_wgs84(lat, lon), (lat, lon))


class ReverseGeocoderTests(unittest.IsolatedAsyncioTestCase):
    async def test_nominatim_converts_china_gcj02_to_wgs84_and_formats_chinese_address(self):
        calls: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            calls.append(req)
            self.assertEqual(req.url.host, "nominatim.openstreetmap.org")
            self.assertIn("wechat-telegram-bridge", req.headers.get("user-agent", ""))
            qs = parse_qs(urlsplit(str(req.url)).query)
            # Must query Nominatim with WGS-84 (~23.175313, 113.259226), not raw GCJ-02 (23.172655, 113.264554)
            self.assertAlmostEqual(float(qs["lat"][0]), 23.175313, places=4)
            self.assertAlmostEqual(float(qs["lon"][0]), 113.259226, places=4)
            return httpx.Response(200, json={
                "name": "广州白云万达广场",
                "display_name": "广州白云万达广场, 501, 云城东路, 三元里街道, 白云区, 广州市, 广东省, 510405, 中国",
                "address": {
                    "mall": "广州白云万达广场",
                    "house_number": "501",
                    "road": "云城东路",
                    "suburb": "三元里街道",
                    "city_district": "白云区",
                    "city": "广州市",
                    "state": "广东省",
                    "postcode": "510405",
                    "country": "中国",
                    "country_code": "cn",
                },
            })

        geo = ReverseGeocoder(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(geo.close)

        res = await geo.resolve(23.172655, 113.264554, coord_system="gcj02")
        self.assertEqual(res, ("广州白云万达广场", "广东省广州市白云区三元里街道云城东路501号"))
        self.assertEqual(len(calls), 1)

        # Nearby coordinate within ~2m GPS jitter hits bounded cache (no second network request)
        cached = await geo.resolve(23.172656, 113.264553, coord_system="gcj02")
        self.assertEqual(cached, ("广州白云万达广场", "广东省广州市白云区三元里街道云城东路501号"))
        self.assertEqual(len(calls), 1)

    async def test_nominatim_chinese_municipality_dedup_and_overseas_address(self):
        from bridge.geocoding import _join_cn_segments

        # Short-form municipality ("上海" + "上海市") deduplicates, while road sharing prefix with district ("东湖区" + "东湖") stays intact
        self.assertEqual(_join_cn_segments(["上海", "上海市", "黄浦区"]), "上海市黄浦区")
        self.assertEqual(_join_cn_segments(["江西省", "南昌市", "东湖区", "东湖"]), "江西省南昌市东湖区东湖")

        def handler(req: httpx.Request) -> httpx.Response:
            qs = parse_qs(urlsplit(str(req.url)).query)
            lat = float(qs["lat"][0])
            if lat > 35:
                return httpx.Response(200, json={
                    "name": "Ferry Building",
                    "display_name": "Ferry Building, 1, Ferry Plaza, San Francisco, California, 94111, United States",
                    "address": {
                        "building": "Ferry Building",
                        "house_number": "1",
                        "road": "Ferry Plaza",
                        "city": "San Francisco",
                        "state": "California",
                        "country": "United States",
                        "country_code": "us",
                    },
                })
            return httpx.Response(200, json={
                "name": "",
                "display_name": "18号, 中山东一路, 外滩街道, 黄浦区, 上海市, 200002, 中国",
                "address": {
                    "house_number": "18号",
                    "road": "中山东一路",
                    "suburb": "外滩街道",
                    "city_district": "黄浦区",
                    "city": "上海市",
                    "state": "上海市",
                    "country": "中国",
                    "country_code": "cn",
                },
            })

        geo = ReverseGeocoder(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(geo.close)

        cn = await geo.resolve(31.2397, 121.4905, coord_system="gcj02")
        self.assertEqual(cn, ("中山东一路18号", "上海市黄浦区外滩街道中山东一路18号"))

        us = await geo.resolve(37.7955, -122.3937, coord_system="gcj02")
        self.assertEqual(us, ("Ferry Building", "1, Ferry Plaza, San Francisco, California, 94111, United States"))

    async def test_nominatim_recovers_prefecture_city_overwritten_by_district(self):
        # Real OSM Nominatim quirk in Guangzhou/Shenzhen: `address["city"]` holds `"白云区"` while `"广州市"`
        # only appears in `display_name`.
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "name": "云城西路南",
                "display_name": "云城西路南, 云城西路, 三元里街道, 白云区, 广州市, 广东省, 510405, 中国",
                "address": {
                    "highway": "云城西路南",
                    "road": "云城西路",
                    "suburb": "三元里街道",
                    "city": "白云区",
                    "state": "广东省",
                    "postcode": "510405",
                    "country": "中国",
                    "country_code": "cn",
                },
            })

        geo = ReverseGeocoder(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(geo.close)

        res = await geo.resolve(23.172655, 113.264554, coord_system="gcj02")
        self.assertEqual(res, ("云城西路南", "广东省广州市白云区三元里街道云城西路"))

    async def test_tencent_map_key_priority_and_fallback_to_nominatim(self):
        hosts: list[str] = []

        def handler(req: httpx.Request) -> httpx.Response:
            hosts.append(req.url.host)
            qs = parse_qs(urlsplit(str(req.url)).query)
            if req.url.host == "apis.map.qq.com":
                self.assertEqual(qs["key"], ["tk_demo"])
                self.assertEqual(qs["get_poi"], ["1"])
                if qs["location"][0].startswith("35."):
                    # Simulate Tencent quota/overseas error -> must fall back to Nominatim
                    return httpx.Response(200, json={"status": 121, "message": "daily limit"})
                # Input was WGS-84 when coord_system="wgs84" -> must be converted to GCJ-02 for Tencent
                lat_s, lon_s = qs["location"][0].split(",")
                self.assertAlmostEqual(float(lat_s), 23.172655, places=4)
                self.assertAlmostEqual(float(lon_s), 113.264554, places=4)
                return httpx.Response(200, json={
                    "status": 0,
                    "result": {
                        "address": "广东省广州市白云区三元里街道云城南二路万达广场",
                        "formatted_addresses": {"recommend": "9号渔村海鲜 (云山店)"},
                        "pois": [{"title": "9号渔村海鲜 (云山店)", "_distance": 12.0}],
                    },
                })
            return httpx.Response(200, json={
                "name": "東京駅",
                "display_name": "東京駅, 丸の内一丁目, 千代田区, 東京都, 日本",
                "address": {"railway": "東京駅", "city": "千代田区", "state": "東京都", "country_code": "jp"},
            })

        geo = ReverseGeocoder(tencent_map_key="tk_demo", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(geo.close)

        # 1) Mainland query in wgs84 mode converts to GCJ-02 for Tencent LBS
        wgs_lat, wgs_lon = gcj02_to_wgs84(23.172655, 113.264554)
        res_cn = await geo.resolve(wgs_lat, wgs_lon, coord_system="wgs84")
        self.assertEqual(res_cn, ("9号渔村海鲜 (云山店)", "广东省广州市白云区三元里街道云城南二路万达广场"))
        self.assertEqual(hosts, ["apis.map.qq.com"])

        # 2) Tencent error falls back to Nominatim seamlessly
        hosts.clear()
        res_jp = await geo.resolve(35.681236, 139.767125, coord_system="gcj02")
        self.assertEqual(res_jp, ("東京駅", "丸の内一丁目, 千代田区, 東京都, 日本"))
        self.assertEqual(hosts, ["apis.map.qq.com", "nominatim.openstreetmap.org"])

    async def test_amap_key_lon_lat_order_empty_list_quirk_and_transient_failure_not_cached(self):
        attempt = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                return httpx.Response(503)
            self.assertEqual(req.url.host, "restapi.amap.com")
            qs = parse_qs(urlsplit(str(req.url)).query)
            # Amap expects lon,lat order
            self.assertEqual(qs["location"], ["116.397428,39.909230"])
            return httpx.Response(200, json={
                "status": "1",
                "regeocode": {
                    "formatted_address": "北京市东城区东华门街道天安门广场",
                    "addressComponent": {
                        "province": "北京市",
                        "city": [],  # Amap returns [] for municipalities
                        "district": "东城区",
                        "township": "东华门街道",
                        "streetNumber": {"street": [], "number": []},
                        "building": {"name": []},
                    },
                    "pois": [{"name": "天安门广场", "distance": "15.0"}],
                    "aois": [],
                },
            })

        geo = ReverseGeocoder(amap_key="ak_demo", transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(geo.close)

        # First call fails (all providers 503) -> returns None and is NOT cached
        self.assertIsNone(await geo.resolve(39.909230, 116.397428, coord_system="gcj02"))
        # Second call retries and succeeds via Amap
        res = await geo.resolve(39.909230, 116.397428, coord_system="gcj02")
        self.assertEqual(res, ("天安门广场", "北京市东城区东华门街道天安门广场"))


class LocationConfigTests(unittest.TestCase):
    def test_location_settings_defaults_toml_env_and_validation(self):
        cfg = BridgeConfig()
        self.assertEqual(cfg.location_coord_system, "gcj02")
        self.assertTrue(cfg.location_reverse_geocode)
        self.assertEqual(cfg.tencent_map_key, "")
        self.assertEqual(cfg.amap_key, "")

        with self.assertRaises(ValueError):
            BridgeConfig(location_coord_system="bd09")

        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                '[bridge]\nlocation_coord_system = "WGS84"\nlocation_reverse_geocode = false\n',
                encoding="utf-8",
            )
            loaded = load_config(
                toml_path,
                environ={
                    "TG_API_ID": "123",
                    "TG_API_HASH": "hash",
                    "TG_BOT_TOKEN": "bot",
                    "WECHAT_TOKEN": "wx",
                    "TENCENT_MAP_KEY": "  tk_123  ",
                    "AMAP_KEY": "  ak_456  ",
                },
            )
            self.assertEqual(loaded.bridge.location_coord_system, "wgs84")
            self.assertFalse(loaded.bridge.location_reverse_geocode)
            self.assertEqual(loaded.bridge.tencent_map_key, "tk_123")
            self.assertEqual(loaded.bridge.amap_key, "ak_456")

            # Removed location behavior env vars are ignored (defaults apply without config.toml)
            ignored = load_config(
                Path(tmp) / "missing.toml",
                environ={
                    "TG_API_ID": "123",
                    "TG_API_HASH": "hash",
                    "TG_BOT_TOKEN": "bot",
                    "WECHAT_TOKEN": "wx",
                    "LOCATION_COORD_SYSTEM": "wgs84",
                    "LOCATION_REVERSE_GEOCODE": "false",
                },
            )
            self.assertEqual(ignored.bridge.location_coord_system, "gcj02")
            self.assertTrue(ignored.bridge.location_reverse_geocode)
