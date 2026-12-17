"""Tests for WeChat mmregioncode dataset and Chinese region localization helpers."""
from __future__ import annotations

import json
import unittest
from pathlib import Path


class RegionDatasetAndLocalizationTests(unittest.TestCase):
    def test_regions_json_structure_pinning_and_byte_limits(self):
        raw = Path("bridge/web/regions.json").read_text(encoding="utf-8")
        tree = json.loads(raw)
        self.assertIsInstance(tree, list)
        self.assertGreaterEqual(len(tree), 240)
        # China Mainland, Hong Kong, Macao, Taiwan are pinned first
        self.assertEqual([node[0] for node in tree[:4]], ["CN", "HK", "MO", "TW"])
        self.assertEqual([node[1] for node in tree[:4]], ["中国大陆", "中国香港", "中国澳门", "中国台湾"])

        count = 0

        def walk(nodes: list, depth: int) -> None:
            nonlocal count
            for node in nodes:
                count += 1
                self.assertGreaterEqual(len(node), 2)
                code, zh = node[0], node[1]
                self.assertIsInstance(code, str)
                self.assertIsInstance(zh, str)
                self.assertTrue(code.strip())
                self.assertTrue(zh.strip())
                self.assertLessEqual(len(code.encode("utf-8")), 64)
                self.assertLessEqual(depth, 3)
                kids = node[-1] if isinstance(node[-1], list) else None
                if kids is not None:
                    walk(kids, depth + 1)

        walk(tree, 1)
        self.assertGreaterEqual(count, 3900)

    def test_resolve_region_zh_hierarchical_aliases_and_fallbacks(self):
        from bridge.regions import resolve_region_zh

        cases = [
            (("CN", "Guangdong", "Guangzhou"), ("中国大陆", "广东", "广州")),
            (("CN", "Guangdong", "Shenzhen"), ("中国大陆", "广东", "深圳")),
            # Official WeChat quirky wire keys vs English display names
            (("CN", "Beijing", "East"), ("中国大陆", "北京", "东城")),
            (("CN", "Beijing", "Dongcheng"), ("中国大陆", "北京", "东城")),
            (("CN", "Shanghai", "Pudong New District"), ("中国大陆", "上海", "浦东新区")),
            (("CN", "Shanghai", "Pudong New Area"), ("中国大陆", "上海", "浦东新区")),
            (("CN", "Shandong", "Texas"), ("中国大陆", "山东", "德州")),
            (("CN", "Shandong", "Dezhou"), ("中国大陆", "山东", "德州")),
            (("CN", "Sichuan", "Pakistan"), ("中国大陆", "四川", "巴中")),
            (("CN", "Sichuan", "Bazhong"), ("中国大陆", "四川", "巴中")),
            (("PK", "", ""), ("巴基斯坦", "", "")),
            (("CN", "Inner Mongolia", "Hohhot"), ("中国大陆", "内蒙古", "呼和浩特")),
            (("CN", "Tibet", "Lhasa"), ("中国大陆", "西藏", "拉萨")),
            # 2-level & 1-level countries/regions
            (("HK", "Kowloon City", ""), ("中国香港", "九龙城区", "")),
            (("HK", "", "Kowloon City"), ("中国香港", "九龙城区", "")),
            (("MO", "Taipa", ""), ("中国澳门", "氹仔", "")),
            (("TW", "Taipei", ""), ("中国台湾", "台北市", "")),
            (("TW", "Taoyuan County", ""), ("中国台湾", "桃园市", "")),
            (("TW", "Taoyuan City", ""), ("中国台湾", "桃园市", "")),
            (("US", "California", "San Francisco"), ("美国", "加利福尼亚州", "旧金山")),
            (("JP", "Tokyo", ""), ("日本", "东京", "")),
            (("SG", "", ""), ("新加坡", "", "")),
            # Already-Chinese values, omitted country, legacy CN+Hong Kong, custom unknown
            (("CN", "广东", "深圳"), ("中国大陆", "广东", "深圳")),
            (("", "Guangdong", "Shenzhen"), ("", "广东", "深圳")),
            (("CN", "Hong Kong", ""), ("中国香港", "", "")),
            (("Mars", "Olympus", "Base"), ("Mars", "Olympus", "Base")),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(resolve_region_zh(*args), expected)

    def test_format_region_zh_modes_and_deduplication(self):
        from bridge.regions import format_region_zh

        self.assertEqual(
            format_region_zh({"country": "CN", "province": "Guangdong", "city": "Guangzhou"}),
            "中国大陆 · 广东 · 广州",
        )
        self.assertEqual(
            format_region_zh({"country": "CN", "province": "Beijing", "city": "Beijing"}),
            "中国大陆 · 北京",
        )
        self.assertEqual(
            format_region_zh({"country": "CN", "province": "", "city": ""}),
            "中国大陆",
        )
        self.assertEqual(
            format_region_zh({"country": "HK", "province": "Central and Western", "city": ""}),
            "中国香港 · 中西区",
        )
        self.assertEqual(
            format_region_zh({"country": "", "province": "", "city": ""}),
            "",
        )
        # Contact-style formatting (omit_cn=True, space-separated)
        self.assertEqual(
            format_region_zh(
                {"country": "CN", "province": "Guangdong", "city": "Shenzhen"},
                sep=" ",
                omit_cn=True,
            ),
            "广东 深圳",
        )
        self.assertEqual(
            format_region_zh(
                {"country": "CN", "province": "Beijing", "city": "Beijing"},
                sep=" ",
                omit_cn=True,
            ),
            "北京",
        )
        self.assertEqual(
            format_region_zh(
                {"country": "CN", "province": None, "city": None},
                sep=" ",
                omit_cn=True,
            ),
            "中国大陆",
        )
        self.assertEqual(
            format_region_zh(
                {"country": "US", "province": "California", "city": "San Francisco"},
                sep=" ",
                omit_cn=True,
            ),
            "美国 加利福尼亚州 旧金山",
        )
        self.assertEqual(
            format_region_zh(
                {"country": "US", "province": "California", "city": None},
                sep=" ",
                omit_cn=True,
            ),
            "美国 加利福尼亚州",
        )

    def test_localize_region_text_handles_flat_strings_and_ambiguity(self):
        from bridge.regions import localize_region_text

        cases = [
            ("Shanghai", "上海"),
            ("Beijing", "北京"),
            ("Shenzhen", "深圳"),
            ("Tokyo", "东京"),
            ("Paris", "巴黎"),
            ("Hangzhou, Zhejiang", "浙江 杭州"),
            ("Guangzhou, Guangdong, China", "广东 广州"),
            ("San Francisco, California, US", "美国 加利福尼亚州 旧金山"),
            ("Guangdong Shenzhen", "广东 深圳"),
            ("US California", "美国 加利福尼亚州"),
            ("上海", "上海"),
            ("广东 深圳", "广东 深圳"),
            # Ambiguous wire code ("East" belongs to Beijing, Hainan, Tianjin) must NOT be guessed flat
            ("East", "East"),
            ("Unknown City XYZ", "Unknown City XYZ"),
            ("", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(localize_region_text(raw), expected)

    def test_region_cache_clears_and_reloads_lazily(self):
        from bridge.regions import clear_region_cache, format_region_zh, region_cache_loaded

        clear_region_cache()
        self.assertFalse(region_cache_loaded())
        self.assertEqual(
            format_region_zh({"country": "CN", "province": "Guangdong", "city": "Guangzhou"}),
            "中国大陆 · 广东 · 广州",
        )
        self.assertTrue(region_cache_loaded())
        clear_region_cache()
        self.assertFalse(region_cache_loaded())

    def test_render_contact_card_localizes_region_only_when_cjk_font_available(self):
        from unittest import mock
        from bridge import cards

        with mock.patch("bridge.cards._font_paths", return_value=(None, None, None, False)):
            png = cards.render_contact_card(
                card_kind="personal",
                nickname="Eva",
                alias="eva_wx",
                region="Beijing",
            )
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        if cards._font_paths()[3]:
            with mock.patch("bridge.cards.localize_region_text", wraps=cards.localize_region_text) as loc_mock:
                png_zh = cards.render_contact_card(
                    card_kind="personal",
                    nickname="Eva",
                    alias="eva_wx",
                    region="Beijing",
                )
            self.assertIsNotNone(png_zh)
            loc_mock.assert_called_once_with("Beijing")


if __name__ == "__main__":
    unittest.main()
