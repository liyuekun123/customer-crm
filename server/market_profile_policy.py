"""Market (country/region) commercial profiles for outreach prioritisation.

Owner-approved 2026-12-03 (Lanjing daily outreach allocation plan v1):
- payment quality only *weights* priority; it never excludes a customer;
- India and similar markets: confirm payment terms before the first quote
  (default 30% advance + balance against B/L copy, or L/C at sight; any credit
  term only with credit insurance);
- KR/JP/EU/US: reliable T/T payers, document/compliance driven.

Pure module: no database writes, no network. An optional JSON file beside the
business database (``market_profiles.json``) or ``CRM_MARKET_PROFILES_FILE``
may override individual fields per ISO2 code; invalid overrides are ignored.

Profiles are *reference* context for AI writing (2026-11-11 owner rule), not
copy templates and not send permission.
"""
from __future__ import annotations

import datetime
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

VERSION = "market-profile-v2-20261204"

# Canonical CRM (Chinese) names plus common English / alias spellings -> ISO2.
_NAME_TO_ISO = {
    "中国": "CN", "印度": "IN", "韩国": "KR", "日本": "JP", "越南": "VN", "泰国": "TH",
    "印尼": "ID", "印度尼西亚": "ID", "马来西亚": "MY", "新加坡": "SG", "菲律宾": "PH",
    "巴基斯坦": "PK", "孟加拉": "BD", "斯里兰卡": "LK", "阿联酋": "AE", "沙特": "SA",
    "沙特阿拉伯": "SA", "以色列": "IL", "科威特": "KW", "约旦": "JO", "卡塔尔": "QA",
    "阿曼": "OM", "巴林": "BH", "土耳其": "TR", "意大利": "IT", "德国": "DE",
    "法国": "FR", "西班牙": "ES", "葡萄牙": "PT", "荷兰": "NL", "比利时": "BE",
    "波兰": "PL", "波兰/德国": "PL", "捷克": "CZ", "奥地利": "AT", "瑞士": "CH",
    "英国": "GB", "希腊": "GR", "罗马尼亚": "RO", "保加利亚": "BG", "匈牙利": "HU",
    "塞尔维亚": "RS", "克罗地亚": "HR", "斯洛文尼亚": "SI", "斯洛伐克": "SK",
    "乌克兰": "UA", "瑞典": "SE", "丹麦": "DK", "芬兰": "FI", "挪威": "NO",
    "爱尔兰": "IE", "美国": "US", "加拿大": "CA", "墨西哥": "MX", "巴西": "BR",
    "阿根廷": "AR", "智利": "CL", "哥伦比亚": "CO", "秘鲁": "PE", "委内瑞拉": "VE",
    "厄瓜多尔": "EC", "乌拉圭": "UY", "巴拉圭": "PY", "澳大利亚": "AU",
    "新西兰": "NZ", "南非": "ZA", "埃及": "EG", "摩洛哥": "MA", "尼日利亚": "NG",
    "肯尼亚": "KE", "突尼斯": "TN", "乌干达": "UG", "几内亚": "GN",
    "中国台湾": "TW", "台湾": "TW", "中国香港": "HK", "香港": "HK",
    "伊朗": "IR", "俄罗斯": "RU", "巴勒斯坦": "PS", "巴勒斯坦地区": "PS",
    "uae": "AE", "u.a.e.": "AE", "united arab emirates": "AE", "ksa": "SA",
    "usa": "US", "u.s.a.": "US", "united states": "US", "uk": "GB",
    "united kingdom": "GB", "great britain": "GB", "england": "GB",
    "south korea": "KR", "korea": "KR", "republic of korea": "KR",
    "viet nam": "VN", "türkiye": "TR", "turkiye": "TR", "czechia": "CZ",
    "czech republic": "CZ", "the netherlands": "NL", "holland": "NL",
}

_EU_CORE = ("DE", "FR", "IT", "ES", "PT", "NL", "BE", "AT", "CH", "GB", "IE",
            "SE", "DK", "FI", "NO")
_EU_EAST = ("PL", "CZ", "RO", "BG", "HU", "RS", "HR", "SI", "SK", "GR", "UA")
_SOUTH_ASIA = ("IN", "PK", "BD", "LK")
_SE_ASIA = ("VN", "TH", "ID", "MY", "PH")
_GULF = ("AE", "SA", "KW", "QA", "OM", "BH", "JO", "IL")
_N_AFRICA = ("EG", "MA", "TN")
_SS_AFRICA = ("ZA", "NG", "KE", "UG", "GN")
_LATAM = ("MX", "BR", "AR", "CL", "CO", "PE", "VE", "EC", "UY", "PY")
_DEVELOPED_APAC = ("KR", "JP", "SG", "TW", "HK", "AU", "NZ")
_NORTH_AMERICA = ("US", "CA")
# Markets with an owner-relevant Christmas / New Year slowdown.
_CHRISTMAS_LULL = set(_EU_CORE) | set(_EU_EAST) | set(_NORTH_AMERICA) | {"AU", "NZ"} | set(_LATAM)
# Boxing Day / St. Stephen's Day (Dec 26): Europe, UK, Australia, New Zealand only
# (NOT US, Canada or Latin America).
_BOXING_DAY_MARKETS = set(_EU_CORE) | set(_EU_EAST) | {"AU", "NZ"}
# Friday-Saturday weekend markets (Saudi Arabia, Kuwait, Qatar, Oman, Bahrain,
# Jordan, Egypt, Israel). UAE shifted to Sat-Sun in 2022.
_FRI_SAT_WEEKEND = {"SA", "KW", "QA", "OM", "BH", "JO", "EG", "IL"}
# Markets where follow-up 2 / 3 recommends WhatsApp when a verified number exists.
_WA_FOLLOWUP_MARKETS = (
    set(_SOUTH_ASIA) | set(_GULF) | set(_N_AFRICA) | set(_SS_AFRICA) | {"TR"}
)
_EID_MARKETS = (
    set(_GULF) | set(_N_AFRICA) | {"TR", "ID", "MY", "PK", "BD"}
) - {"IL"}
_DIWALI_MARKETS = {"IN", "LK", "MY", "SG"}
_CNY_MARKETS = {"CN", "TW", "HK", "SG", "MY", "VN"}

# Compact multi-year movable/lunar commercial holiday windows (local dates, inclusive).
_KEY_HOLIDAY_WINDOWS: tuple[tuple[str, frozenset[str], tuple[tuple[str, str], ...]], ...] = (
    ("Diwali", frozenset(_DIWALI_MARKETS), (
        ("2025-10-20", "2025-10-21"),
        ("2026-11-08", "2026-11-09"),
        ("2027-10-29", "2027-10-30"),
        ("2028-10-17", "2028-10-18"),
    )),
    ("Holi", frozenset({"IN"}), (
        ("2025-03-14", "2025-03-14"),
        ("2026-03-04", "2026-03-04"),
        ("2027-03-22", "2027-03-22"),
        ("2028-03-11", "2028-03-11"),
    )),
    ("Eid al-Fitr", frozenset(_EID_MARKETS), (
        ("2025-03-30", "2025-04-01"),
        ("2026-03-20", "2026-03-22"),
        ("2027-03-09", "2027-03-11"),
        ("2028-02-26", "2028-02-28"),
    )),
    ("Eid al-Adha", frozenset(_EID_MARKETS), (
        ("2025-06-06", "2025-06-08"),
        ("2026-05-27", "2026-05-29"),
        ("2027-05-16", "2027-05-18"),
        ("2028-05-05", "2028-05-07"),
    )),
    ("Chinese New Year", frozenset(_CNY_MARKETS), (
        ("2025-01-28", "2025-02-02"),
        ("2026-02-16", "2026-02-21"),
        ("2027-02-05", "2027-02-10"),
        ("2028-01-25", "2028-01-30"),
    )),
    ("Seollal", frozenset({"KR"}), (
        ("2025-01-28", "2025-01-30"),
        ("2026-02-16", "2026-02-18"),
        ("2027-02-06", "2027-02-08"),
        ("2028-01-26", "2028-01-28"),
    )),
    ("Chuseok", frozenset({"KR"}), (
        ("2025-10-05", "2025-10-07"),
        ("2026-09-24", "2026-09-26"),
        ("2027-09-14", "2027-09-16"),
        ("2028-10-02", "2028-10-04"),
    )),
    ("Buddha's Birthday", frozenset({"KR", "HK"}), (
        ("2025-05-05", "2025-05-05"),
        ("2026-05-24", "2026-05-24"),
        ("2027-05-13", "2027-05-13"),
        ("2028-05-02", "2028-05-02"),
    )),
    ("Vesak Day", frozenset({"SG", "MY", "TH"}), (
        ("2025-05-12", "2025-05-12"),
        ("2026-05-31", "2026-05-31"),
        ("2027-05-20", "2027-05-20"),
        ("2028-05-09", "2028-05-09"),
    )),
    ("Hung Kings' Day", frozenset({"VN"}), (
        ("2025-04-07", "2025-04-07"),
        ("2026-04-26", "2026-04-26"),
        ("2027-04-16", "2027-04-16"),
        ("2028-04-04", "2028-04-04"),
    )),
    ("Dragon Boat Festival", frozenset({"TW", "HK"}), (
        ("2025-05-31", "2025-05-31"),
        ("2026-06-19", "2026-06-19"),
        ("2027-06-09", "2027-06-09"),
        ("2028-05-28", "2028-05-28"),
    )),
    ("Mid-Autumn Festival", frozenset({"TW", "HK"}), (
        ("2025-10-06", "2025-10-06"),
        ("2026-09-25", "2026-09-25"),
        ("2027-09-15", "2027-09-15"),
        ("2028-10-03", "2028-10-03"),
    )),
)

# Fixed-date national public holidays per ISO2 (month, day) -> holiday name.
# Christmas (Dec 25), New Year (Jan 1) for _CHRISTMAS_LULL, and Boxing Day (Dec 26)
# for _BOXING_DAY_MARKETS are checked first in key_holiday() to preserve exact labels.
_FIXED_NATIONAL_HOLIDAYS: dict[str, dict[tuple[int, int], str]] = {
    "IT": {
        (1, 6): "Epiphany", (4, 25): "Liberation Day", (5, 1): "Labour Day",
        (6, 2): "Republic Day", (8, 15): "Ferragosto", (11, 1): "All Saints' Day",
        (12, 8): "Immaculate Conception",
    },
    "DE": {(5, 1): "Labour Day", (10, 3): "German Unity Day"},
    "FR": {
        (5, 1): "Labour Day", (5, 8): "Victory in Europe Day", (7, 14): "Bastille Day",
        (8, 15): "Assumption Day", (11, 1): "All Saints' Day", (11, 11): "Armistice Day",
    },
    "ES": {
        (1, 6): "Epiphany", (5, 1): "Labour Day", (8, 15): "Assumption Day",
        (10, 12): "National Day of Spain", (11, 1): "All Saints' Day",
        (12, 6): "Constitution Day", (12, 8): "Immaculate Conception",
    },
    "PL": {
        (1, 6): "Epiphany", (5, 1): "Labour Day", (5, 3): "Constitution Day",
        (8, 15): "Assumption Day", (11, 1): "All Saints' Day",
        (11, 11): "Independence Day", (12, 24): "Christmas Eve",
    },
    "NL": {(4, 27): "King's Day"},
    "BE": {
        (5, 1): "Labour Day", (7, 21): "Belgian National Day",
        (8, 15): "Assumption Day", (11, 1): "All Saints' Day", (11, 11): "Armistice Day",
    },
    "PT": {
        (4, 25): "Freedom Day", (5, 1): "Labour Day", (6, 10): "Portugal Day",
        (8, 15): "Assumption Day", (10, 5): "Republic Day",
        (11, 1): "All Saints' Day", (12, 1): "Restoration of Independence",
        (12, 8): "Immaculate Conception",
    },
    "CZ": {
        (5, 1): "Labour Day", (5, 8): "Liberation Day", (7, 5): "Saints Cyril & Methodius Day",
        (7, 6): "Jan Hus Day", (9, 28): "Statehood Day", (10, 28): "Independent Czechoslovak State Day",
        (11, 17): "Struggle for Freedom Day", (12, 24): "Christmas Eve",
    },
    "AT": {
        (1, 6): "Epiphany", (5, 1): "Labour Day", (8, 15): "Assumption Day",
        (10, 26): "National Day", (11, 1): "All Saints' Day", (12, 8): "Immaculate Conception",
    },
    "CH": {(8, 1): "Swiss National Day"},
    "RO": {
        (1, 2): "Day after New Year", (1, 6): "Epiphany", (1, 24): "Unification Day",
        (5, 1): "Labour Day", (6, 1): "Children's Day", (8, 15): "Assumption Day",
        (11, 30): "St. Andrew's Day", (12, 1): "Great Union Day",
    },
    "HU": {
        (3, 15): "National Day", (5, 1): "Labour Day",
        (8, 20): "St. Stephen's Day", (10, 23): "National Day", (11, 1): "All Saints' Day",
    },
    "SK": {
        (1, 6): "Epiphany", (5, 1): "Labour Day", (5, 8): "Victory Day",
        (7, 5): "Saints Cyril & Methodius Day", (8, 29): "SNP Anniversary",
        (11, 1): "All Saints' Day", (11, 17): "Freedom & Democracy Day", (12, 24): "Christmas Eve",
    },
    "SE": {(1, 6): "Epiphany", (5, 1): "Labour Day", (6, 6): "National Day of Sweden", (12, 24): "Christmas Eve"},
    "FI": {(1, 6): "Epiphany", (5, 1): "May Day", (12, 6): "Independence Day"},
    "NO": {(5, 1): "Labour Day", (5, 17): "Constitution Day"},
    "IE": {(3, 17): "St. Patrick's Day"},
    "GR": {(1, 6): "Epiphany", (3, 25): "Independence Day", (5, 1): "Labour Day", (8, 15): "Assumption Day", (10, 28): "Ohi Day"},
    "KR": {
        (1, 1): "New Year's Day", (3, 1): "Independence Movement Day", (5, 5): "Children's Day",
        (6, 6): "Memorial Day", (8, 15): "Liberation Day", (10, 3): "National Foundation Day",
        (10, 9): "Hangul Day", (12, 25): "Christmas Day",
    },
    "JP": {
        (1, 1): "New Year's Day", (1, 2): "New Year Holiday", (1, 3): "New Year Holiday",
        (2, 11): "National Foundation Day", (2, 23): "Emperor's Birthday",
        (4, 29): "Showa Day", (5, 3): "Constitution Memorial Day",
        (5, 4): "Greenery Day", (5, 5): "Children's Day", (8, 11): "Mountain Day",
        (11, 3): "Culture Day", (11, 23): "Labour Thanksgiving Day",
    },
    "VN": {(1, 1): "New Year's Day", (4, 30): "Reunification Day", (5, 1): "Labour Day", (9, 2): "National Day"},
    "MY": {(1, 1): "New Year's Day", (5, 1): "Labour Day", (8, 31): "Merdeka Day", (9, 16): "Malaysia Day", (12, 25): "Christmas Day"},
    "SG": {(1, 1): "New Year's Day", (5, 1): "Labour Day", (8, 9): "National Day", (12, 25): "Christmas Day"},
    "TH": {
        (1, 1): "New Year's Day", (4, 6): "Chakri Memorial Day",
        (4, 13): "Songkran", (4, 14): "Songkran", (4, 15): "Songkran",
        (5, 1): "Labour Day", (5, 4): "Coronation Day", (6, 3): "Queen's Birthday",
        (7, 28): "King's Birthday", (8, 12): "Mother's Day", (10, 13): "King Bhumibol Memorial Day",
        (10, 23): "Chulalongkorn Day", (12, 5): "National Day", (12, 10): "Constitution Day",
        (12, 31): "New Year's Eve",
    },
    "ID": {(1, 1): "New Year's Day", (5, 1): "Labour Day", (6, 1): "Pancasila Day", (8, 17): "Independence Day", (12, 25): "Christmas Day"},
    "TW": {(1, 1): "New Year's Day", (2, 28): "Peace Memorial Day", (4, 4): "Children's Day", (4, 5): "Tomb Sweeping Day", (5, 1): "Labour Day", (10, 10): "National Day"},
    "HK": {(1, 1): "New Year's Day", (5, 1): "Labour Day", (7, 1): "HKSAR Establishment Day", (10, 1): "National Day", (12, 25): "Christmas Day", (12, 26): "Boxing Day"},
    "IN": {(1, 26): "Republic Day", (8, 15): "Independence Day", (10, 2): "Gandhi Jayanti", (12, 25): "Christmas Day"},
    "TR": {(1, 1): "New Year's Day", (4, 23): "National Sovereignty Day", (5, 1): "Labour Day", (5, 19): "Youth & Sports Day", (7, 15): "Democracy Day", (8, 30): "Victory Day", (10, 29): "Republic Day"},
    "AE": {(1, 1): "New Year's Day", (12, 2): "UAE National Day", (12, 3): "UAE National Day Holiday"},
    "SA": {(2, 22): "Founding Day", (9, 23): "Saudi National Day"},
    "EG": {(1, 7): "Coptic Christmas", (1, 25): "Revolution Day", (4, 25): "Sinai Liberation Day", (5, 1): "Labour Day", (6, 30): "June 30 Revolution", (7, 23): "Revolution Day", (10, 6): "Armed Forces Day"},
    "US": {(6, 19): "Juneteenth", (7, 4): "Independence Day"},
    "CA": {(7, 1): "Canada Day"},
    "MX": {(5, 1): "Labour Day", (9, 16): "Independence Day"},
    "BR": {(4, 21): "Tiradentes Day", (5, 1): "Labour Day", (9, 7): "Independence Day", (10, 12): "Our Lady of Aparecida", (11, 2): "All Souls' Day", (11, 15): "Republic Proclamation Day", (11, 20): "Black Consciousness Day"},
    "AR": {(5, 1): "Labour Day", (5, 25): "May Revolution Day", (7, 9): "Independence Day", (12, 8): "Immaculate Conception"},
    "CL": {(5, 1): "Labour Day", (9, 18): "Independence Day", (9, 19): "Army Day", (12, 8): "Immaculate Conception"},
    "CO": {(5, 1): "Labour Day", (7, 20): "Independence Day", (8, 7): "Battle of Boyaca", (12, 8): "Immaculate Conception"},
    "PE": {(5, 1): "Labour Day", (7, 28): "Independence Day", (7, 29): "Independence Day", (12, 8): "Immaculate Conception"},
    "AU": {(1, 26): "Australia Day", (4, 25): "ANZAC Day"},
    "NZ": {(2, 6): "Waitangi Day", (4, 25): "ANZAC Day"},
}

# Gregorian Easter-derived national holidays (computed algorithmically for any year).
_GOOD_FRIDAY_MARKETS = frozenset({
    "DE", "ES", "PT", "CZ", "GB", "IE", "SE", "DK", "FI", "NO", "CH",
    "SK", "HU", "AU", "NZ", "CA", "BR", "SG", "ID", "HK", "CL", "CO", "PE", "AR",
})
_EASTER_MONDAY_MARKETS = frozenset({
    "IT", "DE", "FR", "NL", "BE", "PL", "CZ", "AT", "CH", "GB", "IE",
    "SE", "DK", "FI", "NO", "HU", "SK", "AU", "NZ", "HK",
})
_ASCENSION_MARKETS = frozenset({"DE", "FR", "NL", "BE", "AT", "CH", "SE", "DK", "FI", "NO"})
_WHIT_MONDAY_MARKETS = frozenset({"DE", "FR", "NL", "BE", "AT", "CH", "DK", "NO", "HU"})
_CORPUS_CHRISTI_MARKETS = frozenset({"PL", "PT", "AT", "BR"})

_TERMS_ADVANCE = "预付30% + 见提单副本付余款，或即期信用证；要账期须走信用保险"
_TERMS_TT = "T/T（可协商短账期）"

_REGION_DEFAULTS: dict[str, dict[str, Any]] = {
    "south_asia": {
        "region": "南亚", "payment_reliability": "medium_low", "q_pay": 0.50,
        "price_sensitivity": 5, "default_terms": _TERMS_ADVANCE,
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("email", "whatsapp"), "cadence_speed": "low_priority",
        "strategy_notes": "降权低频培育；热线索仍优先，报价前先确认预付30%+见提单副本余款或即期L/C",
    },
    "se_asia": {
        "region": "东南亚", "payment_reliability": "medium", "q_pay": 0.9,
        "price_sensitivity": 4, "default_terms": "T/T 或即期信用证",
        "quote_precondition": None,
        "preferred_channels": ("email", "whatsapp"), "cadence_speed": "fast",
        "strategy_notes": "价格+现货/交期；WhatsApp 响应较好",
    },
    "turkey": {
        "region": "土耳其", "payment_reliability": "medium", "q_pay": 0.9,
        "price_sensitivity": 5, "default_terms": "预付或 CAD",
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("email", "whatsapp"), "cadence_speed": "fast",
        "strategy_notes": "价格与交期驱动；决策快",
    },
    "gulf": {
        "region": "中东", "payment_reliability": "medium", "q_pay": 0.9,
        "price_sensitivity": 4, "default_terms": "预付或信用证",
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("whatsapp", "email"), "cadence_speed": "fast",
        "strategy_notes": "贸易商多，确认转口与终端；注意周五/周六周末",
    },
    "n_africa": {
        "region": "北非", "payment_reliability": "medium_low", "q_pay": 0.8,
        "price_sensitivity": 5, "default_terms": _TERMS_ADVANCE,
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("whatsapp", "email"), "cadence_speed": "fast",
        "strategy_notes": "外汇与付款风险高，优先预付/信用证",
    },
    "ss_africa": {
        "region": "撒哈拉以南非洲", "payment_reliability": "medium_low", "q_pay": 0.8,
        "price_sensitivity": 5, "default_terms": _TERMS_ADVANCE,
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("whatsapp", "email"), "cadence_speed": "fast",
        "strategy_notes": "付款风险高；先确认付款方式",
    },
    "latam": {
        "region": "拉美", "payment_reliability": "medium_low", "q_pay": 0.85,
        "price_sensitivity": 5, "default_terms": "预付或信用证",
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("email", "whatsapp"), "cadence_speed": "fast",
        "strategy_notes": "价格与整柜物流；付款先确认",
    },
    "eu_core": {
        "region": "西欧/北欧", "payment_reliability": "high", "q_pay": 1.20,
        "price_sensitivity": 3, "default_terms": _TERMS_TT,
        "quote_precondition": None,
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "核心重点市场；REACH/合规文件、供应稳定、第二供应商定位；触达精准",
    },
    "eu_east": {
        "region": "中东欧", "payment_reliability": "medium_high", "q_pay": 1.15,
        "price_sensitivity": 4, "default_terms": _TERMS_TT,
        "quote_precondition": None,
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "核心重点市场；价格与 REACH 文件兼顾",
    },
    "developed_apac": {
        "region": "日韩及发达亚太", "payment_reliability": "high", "q_pay": 1.20,
        "price_sensitivity": 3, "default_terms": _TERMS_TT,
        "quote_precondition": None,
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "核心重点市场；正式语气；COA 一致性、资料齐全、响应快",
    },
    "north_america": {
        "region": "北美", "payment_reliability": "high", "q_pay": 1.05,
        "price_sensitivity": 3, "default_terms": "T/T 或 Net 30",
        "quote_precondition": None,
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "稳定供货、交期、库存位置",
    },
    "china": {
        "region": "中国", "payment_reliability": "medium", "q_pay": 1.0,
        "price_sensitivity": 4, "default_terms": "款到发货", "quote_precondition": None,
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "",
    },
    "unknown": {
        "region": "未知", "payment_reliability": "unknown", "q_pay": 0.9,
        "price_sensitivity": 3, "default_terms": "报价前确认付款方式",
        "quote_precondition": "confirm_payment_terms_before_first_quote",
        "preferred_channels": ("email",), "cadence_speed": "normal",
        "strategy_notes": "国家未核实：先补国家/时区",
    },
}

_REGION_BY_ISO: dict[str, str] = {}
for _group, _codes in (("south_asia", _SOUTH_ASIA), ("se_asia", _SE_ASIA),
                       ("gulf", _GULF), ("n_africa", _N_AFRICA),
                       ("ss_africa", _SS_AFRICA), ("latam", _LATAM),
                       ("eu_core", _EU_CORE), ("eu_east", _EU_EAST),
                       ("developed_apac", _DEVELOPED_APAC),
                       ("north_america", _NORTH_AMERICA)):
    for _code in _codes:
        _REGION_BY_ISO[_code] = _group
_REGION_BY_ISO.update({"TR": "turkey", "CN": "china"})

# Per-ISO strategic tilt (owner-approved 2026-12-04): elevate MY/VN alongside KR/SG/EU.
_ISO_DEFAULTS: dict[str, dict[str, Any]] = {
    "MY": {"q_pay": 1.15, "cadence_speed": "normal",
           "strategy_notes": "重点东南亚市场；价格+稳定交期+合规资料；WhatsApp与邮件双线配合"},
    "VN": {"q_pay": 1.15, "cadence_speed": "normal",
           "strategy_notes": "重点东南亚市场；母粒与改性厂集中，强调现货交期与稳定供货"},
}

LOW_PRIORITY_MARKETS = frozenset(_SOUTH_ASIA)
FOCUS_MARKETS = frozenset({"KR", "MY", "SG", "VN"} | set(_EU_CORE) | set(_EU_EAST))

CADENCE_SPEED_FACTOR = {"fast": 0.85, "normal": 1.0, "slow": 1.2, "low_priority": 1.6}
LULL_START = (12, 20)
LULL_END = (1, 5)
PRE_LULL_START = (12, 1)


@lru_cache(maxsize=1)
def _iso3166_names() -> dict[str, str]:
    try:
        out = {}
        for line in Path("/usr/share/zoneinfo/iso3166.tab").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                code, name = line.split("\t", 1)
                out[name.strip().casefold()] = code.strip().upper()
        return out
    except (OSError, ValueError):
        return {}


def iso2(country: Any) -> str | None:
    """Normalise mixed Chinese/English CRM country text to ISO2 (or None)."""
    raw = str(country or "").strip()
    if not raw:
        return None
    if len(raw) == 2 and raw.isascii() and raw.isalpha():
        return raw.upper()
    key = raw.casefold()
    if raw in _NAME_TO_ISO:
        return _NAME_TO_ISO[raw]
    if key in _NAME_TO_ISO:
        return _NAME_TO_ISO[key]
    try:
        from importers import common as _C
        canonical = _C.normalize_country(raw)
    except Exception:
        canonical = None
    if canonical and canonical in _NAME_TO_ISO:
        return _NAME_TO_ISO[canonical]
    return _iso3166_names().get(key)


def _override_path() -> Path | None:
    explicit = os.environ.get("CRM_MARKET_PROFILES_FILE")
    if explicit:
        return Path(explicit).expanduser()
    db_path = os.environ.get("CRM_DB")
    return Path(db_path).expanduser().parent / "market_profiles.json" if db_path else None


_ALLOWED_OVERRIDE = {"q_pay", "progress_multiplier", "price_sensitivity", "default_terms",
                     "quote_precondition", "preferred_channels", "cadence_speed",
                     "strategy_notes", "payment_reliability"}


def _overrides() -> dict[str, dict[str, Any]]:
    path = _override_path()
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for code, fields in (data.get("markets") or {}).items() if isinstance(data, dict) else ():
        if not isinstance(fields, dict):
            continue
        clean = {k: v for k, v in fields.items() if k in _ALLOWED_OVERRIDE}
        if "q_pay" in clean:
            try:
                clean["q_pay"] = min(1.2, max(0.5, float(clean["q_pay"])))
            except (TypeError, ValueError):
                clean.pop("q_pay")
        if "progress_multiplier" in clean:
            try:
                clean["progress_multiplier"] = min(1.15, max(0.85, float(clean["progress_multiplier"])))
            except (TypeError, ValueError):
                clean.pop("progress_multiplier")
        if clean.get("cadence_speed") not in (None, *CADENCE_SPEED_FACTOR):
            clean.pop("cadence_speed")
        out[str(code).upper()] = clean
    return out


def default_profile_for(country: Any) -> dict[str, Any]:
    """Immutable baseline market profile without any market_profiles.json override."""
    code = iso2(country)
    group = _REGION_BY_ISO.get(code or "", "unknown")
    base = dict(_REGION_DEFAULTS[group])
    if code in _ISO_DEFAULTS:
        base.update(_ISO_DEFAULTS[code])
    base["preferred_channels"] = list(base.get("preferred_channels") or ())
    base.setdefault("progress_multiplier", 1.0)
    base.update({
        "version": VERSION, "iso2": code, "market_group": group,
        "strategic_tier": ("focus" if code in FOCUS_MARKETS
                           else "low_priority" if code in LOW_PRIORITY_MARKETS else "standard"),
        "weekend": "fri_sat" if code in _FRI_SAT_WEEKEND else "sat_sun",
        "christmas_lull_market": code in _CHRISTMAS_LULL,
        "cadence_factor": CADENCE_SPEED_FACTOR.get(base.get("cadence_speed"), 1.0),
    })
    return base


def profile_for(country: Any) -> dict[str, Any]:
    code = iso2(country)
    base = default_profile_for(country)
    base.update(_overrides().get(code or "", {}))
    base["preferred_channels"] = list(base.get("preferred_channels") or ())
    base["cadence_factor"] = CADENCE_SPEED_FACTOR.get(base.get("cadence_speed"), 1.0)
    return base


def seasonal_state(profile: dict[str, Any], local_date: datetime.date) -> str | None:
    """``lull`` inside 12-20..01-05, ``pre_lull`` 12-01..12-19, else None."""
    if not profile.get("christmas_lull_market"):
        return None
    md = (local_date.month, local_date.day)
    if md >= LULL_START or md <= LULL_END:
        return "lull"
    if PRE_LULL_START <= md < LULL_START:
        return "pre_lull"
    return None


def weekend_weekdays(country: Any) -> frozenset[int]:
    """Return local weekend weekday indices (Mon=0 .. Sun=6) for ``country``."""
    code = iso2(country)
    if code in _FRI_SAT_WEEKEND:
        return frozenset({4, 5})
    return frozenset({5, 6})


def work_weekdays(country: Any) -> frozenset[int]:
    """Return local business weekday indices (Mon=0 .. Sun=6) for ``country``."""
    return frozenset(range(7)) - weekend_weekdays(country)


@lru_cache(maxsize=64)
def _gregorian_easter(year: int) -> datetime.date:
    """Anonymous Gregorian algorithm for Western Easter Sunday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return datetime.date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """Return the nth (1-based; or -1 for last) occurrence of weekday (Mon=0..Sun=6)."""
    if n > 0:
        first = datetime.date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + datetime.timedelta(days=offset + (n - 1) * 7)
    next_month = datetime.date(year + 1, 1, 1) if month == 12 else datetime.date(year, month + 1, 1)
    last = next_month - datetime.timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - datetime.timedelta(days=offset)


def _floating_national_holiday(local_date: datetime.date, code: str) -> str | None:
    y = local_date.year
    # Easter-derived public holidays
    if code in _GOOD_FRIDAY_MARKETS or code in _EASTER_MONDAY_MARKETS or code in _ASCENSION_MARKETS or code in _WHIT_MONDAY_MARKETS or code in _CORPUS_CHRISTI_MARKETS:
        easter = _gregorian_easter(y)
        delta = (local_date - easter).days
        if delta == -2 and code in _GOOD_FRIDAY_MARKETS:
            return "Good Friday"
        if delta == 1 and code in _EASTER_MONDAY_MARKETS:
            return "Easter Monday"
        if delta == 39 and code in _ASCENSION_MARKETS:
            return "Ascension Day"
        if delta == 50 and code in _WHIT_MONDAY_MARKETS:
            return "Whit Monday"
        if delta == 60 and code in _CORPUS_CHRISTI_MARKETS:
            return "Corpus Christi"
    # Nth-weekday public holidays
    if code == "US":
        if local_date == _nth_weekday(y, 1, 0, 3):
            return "Martin Luther King Jr. Day"
        if local_date == _nth_weekday(y, 5, 0, -1):
            return "Memorial Day"
        if local_date == _nth_weekday(y, 9, 0, 1):
            return "Labor Day"
        if local_date == _nth_weekday(y, 11, 3, 4):
            return "Thanksgiving Day"
    elif code == "GB":
        if local_date == _nth_weekday(y, 5, 0, 1):
            return "Early May Bank Holiday"
        if local_date == _nth_weekday(y, 5, 0, -1):
            return "Spring Bank Holiday"
        if local_date == _nth_weekday(y, 8, 0, -1):
            return "Summer Bank Holiday"
    elif code == "CA":
        if local_date == _nth_weekday(y, 9, 0, 1):
            return "Labour Day"
    elif code == "JP":
        if local_date == _nth_weekday(y, 1, 0, 2):
            return "Coming of Age Day"
        if local_date == _nth_weekday(y, 7, 0, 3):
            return "Marine Day"
        if local_date == _nth_weekday(y, 9, 0, 3):
            return "Respect for the Aged Day"
        if local_date == _nth_weekday(y, 10, 0, 2):
            return "Sports Day"
    return None


def key_holiday(local_date: datetime.date, country: Any) -> str | None:
    """Return holiday name when ``local_date`` falls on a national/major market holiday."""
    code = iso2(country)
    if not code:
        return None
    md = (local_date.month, local_date.day)
    if code in _CHRISTMAS_LULL and md in ((12, 25), (1, 1)):
        return "Christmas/New Year"
    if code in _BOXING_DAY_MARKETS and md == (12, 26):
        return "Boxing Day"
    iso_day = local_date.isoformat()
    for name, markets, ranges in _KEY_HOLIDAY_WINDOWS:
        if code not in markets:
            continue
        for start, end in ranges:
            if start <= iso_day <= end:
                return name
    fixed = _FIXED_NATIONAL_HOLIDAYS.get(code)
    if fixed and md in fixed:
        return fixed[md]
    return _floating_national_holiday(local_date, code)


def is_workday(local_date: datetime.date, country: Any) -> bool:
    """True when ``local_date`` is neither a local weekend nor a major holiday."""
    if local_date.weekday() in weekend_weekdays(country):
        return False
    return key_holiday(local_date, country) is None


def recommend_channel(
    country: Any,
    *,
    cadence_step: int | None = None,
    has_verified_whatsapp: bool = False,
    whatsapp_number: str | None = None,
) -> dict[str, Any]:
    """Advisory channel suggestion for follow-up 2 / 3 in WA-heavy markets.

    Never auto-switches channel and never grants approval/send permission.
    """
    code = iso2(country)
    if (
        code in _WA_FOLLOWUP_MARKETS
        and cadence_step in (2, 3)
        and has_verified_whatsapp
    ):
        return {
            "recommended_channel": "whatsapp",
            "advisory_only": True,
            "human_approval_required": True,
            "auto_switch": False,
            "cadence_step": int(cadence_step),
            "market": code,
            "whatsapp_number": whatsapp_number,
            "reason": f"{code} 市场跟进第 {int(cadence_step)} 轮且已有核验 WhatsApp 号码，建议优先考虑 WhatsApp（仅供参考，仍需人工审批，不自动换渠道）",
        }
    return {
        "recommended_channel": "email",
        "advisory_only": True,
        "human_approval_required": True,
        "auto_switch": False,
        "cadence_step": cadence_step,
        "market": code,
        "whatsapp_number": None,
        "reason": None,
    }
