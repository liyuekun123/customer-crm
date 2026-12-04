"""Regression tests for accented/localized/composite country -> IANA timezone resolution."""
from __future__ import annotations

import unittest

from importers import common as COMMON
import services as SV


class CountryTimezoneResolutionTests(unittest.TestCase):
    def test_accented_localized_and_composite_countries_resolve_to_iana_tz(self):
        cases = {
            "Perú": ("秘鲁", "America/Lima"),
            "Peru": ("秘鲁", "America/Lima"),
            "Algérie": ("阿尔及利亚", "Africa/Algiers"),
            "México": ("墨西哥", "America/Mexico_City"),
            "España": ("西班牙", "Europe/Madrid"),
            "Türkiye": ("土耳其", "Europe/Istanbul"),
            "Uzbekistan": ("乌兹别克斯坦", "Asia/Tashkent"),
            "China": ("中国", "Asia/Shanghai"),
            "Kosovo": ("科索沃", "Europe/Belgrade"),
            "Беларусь": ("白俄罗斯", "Europe/Minsk"),
            "黎巴嫩": ("黎巴嫩", "Asia/Beirut"),
        }
        for raw, (expected_cn, expected_tz) in cases.items():
            self.assertEqual(COMMON.normalize_country(raw), expected_cn, raw)
            self.assertEqual(SV.tz_for(raw), expected_tz, raw)
            plan = SV.send_plan(raw, None)
            self.assertEqual(plan["tz"], expected_tz, raw)
            self.assertTrue(plan["email_bj"], raw)

    def test_composite_country_label_resolves_primary_zone(self):
        self.assertEqual(SV.tz_for("瑞典/全球集团"), "Europe/Stockholm")
        self.assertIsNone(SV.tz_for("待确认"))


if __name__ == "__main__":
    unittest.main()
