"""Customs Bill-of-Lading Anomaly Detection & Supplier-Switching Radar.

Completely standalone analytical module hosted inside Lanjing CRM (same PostgreSQL
database, dedicated ``customs_radar_*`` tables):
- Never reads, deduplicates against, or mutates CRM ``customers``, ``contacts``,
  ``prospect_candidates``, ``email_outbox``, or ``tasks``.
- Never triggers outbound email/WhatsApp drafts, approvals, or AI outreach.
- Parses Tendata (and generic) ``.xlsx`` / ``.csv`` exports using stdlib + openpyxl
  (zero pandas / python-multipart dependency).
- Exposes rate-limited warning logs and structured runtime counters for ``/api/health``.
"""
from __future__ import annotations

import base64
import csv
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import html as html_lib
import io
import json
import logging
import math
import re
import statistics
import threading
import time
import uuid
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from db import DB_ACCESS, now_str

LOG = logging.getLogger("crm.customs_radar")
_BJ_TZ = timezone(timedelta(hours=8))

# ---------------------------------------------------------------------------
# Structured runtime observability (never silent except:pass)
# ---------------------------------------------------------------------------
_STATS_LOCK = threading.Lock()
_STATS: dict[str, Any] = {
    "import_runs": 0,
    "import_ok": 0,
    "import_errors": 0,
    "recompute_runs": 0,
    "recompute_errors": 0,
    "last_import_at": None,
    "last_recompute_at": None,
    "last_error": None,
    "active_shipments": 0,
    "active_buyers": 0,
    "warn_last_ts": 0.0,
}

_SCHEMA_READY_LOCK = threading.Lock()
_SCHEMA_READY_KEYS: set[str] = set()


def _rate_limited_warn(msg: str, *args: Any) -> None:
    now_ts = time.monotonic()
    with _STATS_LOCK:
        if now_ts - float(_STATS["warn_last_ts"]) < 60.0:
            return
        _STATS["warn_last_ts"] = now_ts
    LOG.warning(msg, *args)


def public_stats() -> dict[str, Any]:
    with _STATS_LOCK:
        return {k: v for k, v in _STATS.items() if k != "warn_last_ts"}


def reset_schema_cache() -> None:
    with _SCHEMA_READY_LOCK:
        _SCHEMA_READY_KEYS.clear()


# ---------------------------------------------------------------------------
# Constants: Default settings, markets, blocklists, Lanjing 92-grade lexicon
# ---------------------------------------------------------------------------
DEFAULT_SETTINGS: dict[str, Any] = {
    "trial_window_days": 60,
    "trial_max_kg": 1000.0,
    "trial_min_history_shipments": 3,
    "drop_silent_days": 90,
    "drop_pct_threshold": 50.0,
    "core_supplier_min_share": 0.40,
    "core_supplier_min_shipments": 3,
    "growth_pct_threshold": 40.0,
    "growth_min_delta_kg": 2000.0,
    "single_supplier_share": 0.80,
    "high_price_premium_pct": 15.0,
}

HARD_EXCLUDED_COUNTRIES = {"Russia", "Iran"}

EUROPE_11 = {
    "Germany", "Italy", "France", "Spain", "Netherlands",
    "Belgium", "Poland", "Portugal", "Czech Republic",
    "United Kingdom", "Romania",
}
FOCUS_5_MARKETS = {"Vietnam", "South Korea", "Malaysia", "Singapore"} | EUROPE_11

COUNTRY_ALIASES: dict[str, str] = {
    "vietnam": "Vietnam", "viet nam": "Vietnam", "vn": "Vietnam", "越南": "Vietnam",
    "south korea": "South Korea", "korea, south": "South Korea", "republic of korea": "South Korea",
    "korea": "South Korea", "kr": "South Korea", "韩国": "South Korea", "大韩民国": "South Korea",
    "malaysia": "Malaysia", "my": "Malaysia", "马来西亚": "Malaysia",
    "singapore": "Singapore", "sg": "Singapore", "新加坡": "Singapore",
    "germany": "Germany", "deutschland": "Germany", "de": "Germany", "德国": "Germany",
    "italy": "Italy", "italia": "Italy", "it": "Italy", "意大利": "Italy",
    "france": "France", "fr": "France", "法国": "France",
    "spain": "Spain", "espana": "Spain", "es": "Spain", "西班牙": "Spain",
    "netherlands": "Netherlands", "holland": "Netherlands", "nl": "Netherlands", "荷兰": "Netherlands",
    "belgium": "Belgium", "be": "Belgium", "比利时": "Belgium",
    "poland": "Poland", "polska": "Poland", "pl": "Poland", "波兰": "Poland",
    "portugal": "Portugal", "pt": "Portugal", "葡萄牙": "Portugal",
    "czech republic": "Czech Republic", "czechia": "Czech Republic", "cz": "Czech Republic", "捷克": "Czech Republic",
    "united kingdom": "United Kingdom", "uk": "United Kingdom", "great britain": "United Kingdom", "gb": "United Kingdom", "英国": "United Kingdom",
    "romania": "Romania", "ro": "Romania", "罗马尼亚": "Romania",
    "indonesia": "Indonesia", "id": "Indonesia", "印度尼西亚": "Indonesia", "印尼": "Indonesia",
    "thailand": "Thailand", "th": "Thailand", "泰国": "Thailand",
    "philippines": "Philippines", "ph": "Philippines", "菲律宾": "Philippines",
    "india": "India", "in": "India", "印度": "India",
    "turkey": "Turkey", "turkiye": "Turkey", "tr": "Turkey", "土耳其": "Turkey",
    "united states": "United States", "usa": "United States", "us": "United States", "u.s.a": "United States", "美国": "United States",
    "japan": "Japan", "jp": "Japan", "日本": "Japan",
    "taiwan": "Taiwan", "tw": "Taiwan", "中国台湾": "Taiwan", "台湾": "Taiwan",
    "china": "China", "cn": "China", "prc": "China", "中国": "China",
    "mexico": "Mexico", "mx": "Mexico", "墨西哥": "Mexico",
    "brazil": "Brazil", "br": "Brazil", "巴西": "Brazil",
    "uae": "UAE", "united arab emirates": "UAE", "阿联酋": "UAE",
    "saudi arabia": "Saudi Arabia", "沙特": "Saudi Arabia", "沙特阿拉伯": "Saudi Arabia",
    "russia": "Russia", "russian federation": "Russia", "ru": "Russia", "俄罗斯": "Russia",
    "iran": "Iran", "islamic republic of iran": "Iran", "ir": "Iran", "伊朗": "Iran",
}

SEED_FORWARDER_PATTERNS: tuple[str, ...] = (
    "to order", "to the order", "same as consignee", "not available", "n/a",
    "logistics", "freight", "forwarding", "forwarder", "shipping line",
    "customs broker", "customs clearance", "cargo service", "express courier",
    "dhl ", "kuehne", "nagel", "db schenker", "schenker ", "dsv ",
    "expeditors", "maersk", "cosco shipping", "sinotrans", "nippon express",
    "ceva logistics", "bollore", "geodis", "hellmann", "pantos", "kerry logistics",
    "bank ltd", "bank limited", "commercial bank", "hsbc ", "citibank", "standard chartered",
)

SEED_NOISE_PATTERNS: tuple[str, ...] = (
    "calcium zinc stabilizer", "ca-zn stabilizer", "ca/zn stabilizer",
    "pvc heat stabilizer", "pvc stabilizer", "lead stabilizer",
    "methyl tin stabilizer", "organotin stabilizer", "barium zinc",
    "epoxidized soybean oil", "eso plasticizer", "dioctyl phthalate",
    "dop plasticizer", "dotp plasticizer",
)

TIER1_GLOBAL_SELLERS: tuple[str, ...] = (
    "basf", "songwon", "si group", "addivant", "adivant", "adeka", "clariant",
    "solvay", "syensqo", "cytec", "albemarle", "icl ", "icl-ip", "lanxess",
    "milliken", "sabo ", "3v sigma", "mayzo", "dover chemical", "everlight",
    "chitec", "sumitomo chemical", "mitsui chemical",
)

ASIA_PEER_SELLERS: tuple[str, ...] = (
    "rianlon", "suqian unitech", "unitech", "qingdao jade", "jadewin",
    "beijing tiangang", "tiangang", "yingkou fengguang", "fengguang",
    "zhejiang wansheng", "wansheng", "shandong brother", "jiangsu yoke",
    "presafe", "shandong ocean", "clean science", "vinati", "dorf ketal",
    "shanxi colorshine", "shanghai xinhao", "zhejiang fengyuan",
)

LEGAL_SUFFIX_RE = re.compile(
    r"\b("
    r"company limited|co\.?\s*ltd\.?|co\.?\s*limited|limited|ltd\.?|inc\.?|incorporated|"
    r"corp\.?|corporation|llc|l\.l\.c\.?|gmbh|g\.m\.b\.h\.?|ag|kg|ohg|"
    r"s\.r\.l\.?|srl|s\.p\.a\.?|spa|s\.a\.s\.?|sas|s\.a\.r\.l\.?|sarl|s\.a\.?|sa|"
    r"sdn\.?\s*bhd\.?|berhad|bhd\.?|pte\.?\s*ltd\.?|pte\.?|private limited|pvt\.?\s*ltd\.?|"
    r"jsc|j\.s\.c\.?|joint stock company|tnhh|cong ty tnhh|cong ty co phan|"
    r"sp\.?\s*z\s*o\.?o\.?|b\.v\.?|bv|n\.v\.?|nv|k\.k\.?|kk|ltda|pty\.?\s*ltd\.?|"
    r"plc|oy|ab|a/s|as|s\.r\.o\.?|sro|d\.o\.o\.?|doo|kft|zrt|e\.u\.?"
    r")\b",
    re.IGNORECASE,
)

# Canonical Lanjing grade & trade-name recognition rules:
# (category, grade_code, tuple_of_patterns_lower)
GRADE_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # Antioxidants & Blends
    ("antioxidant", "AO-1010", ("ao-1010", "ao 1010", "antioxidant 1010", "irganox 1010", "songnox 1010", "anox 20", "evernox 10", "6683-19-8")),
    ("antioxidant", "AO-1076", ("ao-1076", "ao 1076", "antioxidant 1076", "irganox 1076", "songnox 1076", "anox pp18", "evernox 76", "2082-79-3")),
    ("antioxidant", "AO-168", ("ao-168", "ao 168", "antioxidant 168", "irgafos 168", "songnox 1680", "alkanox 240", "everfos 168", "31570-04-4")),
    ("antioxidant", "AO-626", ("ao-626", "ao 626", "antioxidant 626", "ultranox 626", "songnox 6260", "alkanox p24", "26741-53-7")),
    ("antioxidant", "THOP", ("thop", "80584-85-6", "tetraphenyl dipropylene")),
    ("antioxidant", "AO-1035", ("ao-1035", "ao 1035", "antioxidant 1035", "irganox 1035", "songnox 1035", "41484-35-9")),
    ("antioxidant", "AO-1024", ("ao-1024", "ao 1024", "irganox md 1024", "md1024", "32687-78-8")),
    ("antioxidant", "AO-1098", ("ao-1098", "ao 1098", "irganox 1098", "songnox 1098", "23128-74-7")),
    ("antioxidant", "AO-1135", ("ao-1135", "ao 1135", "irganox 1135", "125643-61-0")),
    ("antioxidant", "AO-1330", ("ao-1330", "ao 1330", "irganox 1330", "ethanox 330", "1709-70-2")),
    ("antioxidant", "AO-1520", ("ao-1520", "ao 1520", "irganox 1520", "irgastab cable kv10", "kv10", "110553-27-0")),
    ("antioxidant", "AO-245", ("ao-245", "ao 245", "irganox 245", "36443-68-2")),
    ("antioxidant", "AO-264", ("ao-264", "bht ", "butylated hydroxytoluene", "128-37-0")),
    ("antioxidant", "AO-2246", ("ao-2246", "antioxidant 2246", "lowinox 22m46", "119-47-1")),
    ("antioxidant", "AO-300", ("ao-300", "santonox", "96-69-5")),
    ("antioxidant", "AO-3114", ("ao-3114", "ao 3114", "irganox 3114", "27676-62-6")),
    ("antioxidant", "AO-5057", ("ao-5057", "irganox 5057", "68411-46-1")),
    ("antioxidant", "AO-565", ("ao-565", "irganox 565", "991-84-4")),
    ("antioxidant", "AO-616", ("ao-616", "wingstay l", "68610-51-5")),
    ("antioxidant", "AO-DLTDP", ("dltdp", "ps800", "irganox ps 800", "123-28-4")),
    ("antioxidant", "AO-DSTDP", ("dstdp", "ps802", "irganox ps 802", "693-36-7")),
    ("antioxidant", "AO-B215", ("b215", "b-215", "irganox b 215", "irganox b215", "songnox 21b")),
    ("antioxidant", "AO-B225", ("b225", "b-225", "irganox b 225", "irganox b225", "songnox 22b")),
    ("antioxidant", "AO-B900", ("b900", "b-900", "irganox b 900", "irganox b900")),
    # HALS
    ("hals", "HALS-944", ("hals-944", "hals 944", "uv-944", "uv 944", "chimassorb 944", "songlight 9440", "sabostab uv 94", "70624-18-9")),
    ("hals", "HALS-622", ("hals-622", "hals 622", "uv-622", "uv 622", "tinuvin 622", "songlight 6220", "sabostab uv 62", "65447-77-0")),
    ("hals", "HALS-770", ("hals-770", "hals 770", "uv-770", "uv 770", "tinuvin 770", "songlight 7700", "sabostab uv 70", "52829-07-9")),
    ("hals", "HALS-783", ("hals-783", "hals 783", "uv-783", "uv 783", "tinuvin 783", "songlight 7830")),
    ("hals", "HALS-119", ("hals-119", "hals 119", "uv-119", "chimassorb 119", "sabostab uv 119", "106990-43-6")),
    ("hals", "HALS-123", ("hals-123", "hals 123", "uv-123", "tinuvin 123", "129757-67-1")),
    ("hals", "HALS-292", ("hals-292", "hals 292", "uv-292", "tinuvin 292", "41556-26-7")),
    ("hals", "HALS-2020", ("hals-2020", "hals 2020", "chimassorb 2020", "192268-64-7")),
    ("hals", "HALS-3346", ("hals-3346", "cyasorb uv 3346", "uv-3346", "82451-48-7")),
    ("hals", "HALS-3529", ("hals-3529", "cyasorb uv 3529", "uv-3529", "193098-40-7")),
    ("hals", "HALS-4050", ("hals-4050", "uvinul 4050", "124172-53-8")),
    ("hals", "HALS-5050", ("hals-5050", "uvinul 5050")),
    # UV Absorbers
    ("uv", "BP-12", ("uv-531", "uv 531", "uv531", "bp-12", "bp12", "chimassorb 81", "cyasorb uv 531", "octabenzone", "1843-05-6")),
    ("uv", "UV-326", ("uv-326", "uv 326", "uv326", "tinuvin 326", "songsorb 3260", "eversorb 73", "3896-11-5")),
    ("uv", "UV-328", ("uv-328", "uv 328", "uv328", "tinuvin 328", "songsorb 3280", "eversorb 74", "25973-55-1")),
    ("uv", "UV-329", ("uv-329", "uv 329", "uv329", "tinuvin 329", "songsorb 3290", "eversorb 72", "3147-75-9")),
    ("uv", "UV-P", ("uv-p", "uv p ", "tinuvin p", "songsorb 1000", "2440-22-4")),
    ("uv", "UV-234", ("uv-234", "uv 234", "uv234", "tinuvin 234", "70321-86-7")),
    ("uv", "UV-360", ("uv-360", "uv 360", "tinuvin 360", "103597-45-1")),
    ("uv", "UV-571", ("uv-571", "uv 571", "tinuvin 571", "125304-04-3")),
    ("uv", "UV-928", ("uv-928", "uv 928", "tinuvin 928", "73936-91-1")),
    ("uv", "UV-1130", ("uv-1130", "uv 1130", "tinuvin 1130", "104810-48-2")),
    ("uv", "UV-1164", ("uv-1164", "uv 1164", "cyasorb uv 1164", "2725-22-6")),
    ("uv", "UV-1577", ("uv-1577", "uv 1577", "tinuvin 1577", "147315-50-2")),
    ("uv", "UV-3030", ("uv-3030", "uv 3030", "uvinul 3030", "178671-58-4")),
    ("uv", "UV-3039", ("uv-3039", "octocrylene", "uvinul 3039", "6197-30-4")),
    ("uv", "Etocrylene", ("etocrylene", "uv-3035", "uvinul 3035", "5232-99-5")),
    ("uv", "UV-3638", ("uv-3638", "cyasorb uv 3638", "18600-59-4")),
    ("uv", "UV-2908", ("uv-2908", "cyasorb uv 2908", "67845-93-6")),
    ("uv", "UV-1084", ("uv-1084", "cyasorb uv 1084", "14516-71-3")),
    ("uv", "UV-1", ("uv-1 ", "uv 1 ", "57834-33-0", "formamidine uv")),
    ("uv", "SEED", ("42774-15-2", "nylostab s-eed")),
    # Flame Retardants
    ("fr", "APP", ("ammonium polyphosphate", "exolit ap", "68333-79-9")),
    ("fr", "MCA", ("melamine cyanurate", "37640-57-6", "melapur mc")),
    ("fr", "MPP", ("melamine polyphosphate", "15541-60-3", "melapur 200")),
    ("fr", "DOPO", ("dopo", "35948-25-5", "phosphaphenanthrene")),
    ("fr", "ADP", ("diethylphosphinate", "exolit op", "225789-38-8")),
    ("fr", "TPP", ("triphenyl phosphate", "115-86-6", "reofos tpp")),
    ("fr", "BDP", ("bisphenol a diphosphate", "fyrolflex bdp", "5945-33-5", "181028-79-5")),
    ("fr", "TCPP", ("tcpp", "13674-84-5", "tris(chloropropyl)")),
    ("fr", "TDCPP", ("tdcpp", "13674-87-8")),
    ("fr", "DBDPE", ("dbdpe", "saytex 8010", "firemaster 2100", "84852-53-9", "decabromodiphenyl ethane")),
    ("fr", "BPS", ("brominated polystyrene", "saytex hp", "88497-56-7")),
    ("fr", "BDDP", ("bddp", "fr-720", "21850-44-2")),
    ("fr", "BR-SBS", ("emerald 3000", "br-sbs", "1195978-93-8", "brominated sbs")),
    ("fr", "BT-93W", ("bt-93", "saytex bt-93", "32588-76-4")),
    ("fr", "BC-52", ("bc-52", "94334-64-2")),
    ("fr", "FR-245", ("fr-245", "25713-60-4")),
    ("fr", "FR-370", ("fr-370", "19186-97-1")),
    ("fr", "FR-1025", ("fr-1025", "59447-57-3")),
    ("fr", "FR-2025", ("fr-2025", "29420-49-3")),
    ("fr", "HPCTP", ("hpctp", "1184-10-7", "phosphazene")),
    ("fr", "KSS", ("63316-43-8", "fr-2025", "potassium diphenylsulfone")),
    ("fr", "ZHS", ("zinc hydroxystannate", "12027-96-2")),
    # Optical Brighteners
    ("ob", "OB-1", ("ob-1", "ob 1", "ob1", "1533-45-5", "brightener 393", "uvitex ob-one")),
    ("ob", "OB", ("uvitex ob", "7128-64-5", "brightener 184", "optical brightener ob")),
    ("ob", "KCB", ("kcb", "5089-22-5", "brightener 367")),
    ("ob", "FP-127", ("fp-127", "fp127", "40470-68-6", "brightener 378")),
    # Nucleating Agents
    ("nucleating", "3988", ("millad 3988", "dmdbs", "135861-56-2", "nucleating agent 3988")),
    ("nucleating", "NA21", ("na-21", "na21", "adekastab na-21", "151841-65-5")),
    # Rubber
    ("rubber", "6PPD", ("6ppd", "santoflex 6ppd", "793-24-8")),
    ("rubber", "RD", ("tmq", "26780-96-1", "antioxidant rd", "flectol tmq")),
    ("rubber", "ZMBT", ("zmbt", "155-04-4")),
    ("rubber", "PCTP", ("pctp", "133-49-3")),
    # Inhibitor
    ("inhibitor", "INHIBITOR-701", ("4-hydroxy-tempo", "4-oh-tempo", "inhibitor 701", "ls-1198", "2226-96-2")),
)

CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hals", ("hals", "hindered amine", "light stabilizer", "light stabiliser", "tinuvin", "chimassorb", "sabostab", "songlight")),
    ("uv", ("uv absorber", "uv stabilizer", "uv stabiliser", "benzotriazole", "benzophenone", "octabenzone", "eversorb", "chiguard", "songsorb", "cyasorb", "uvinul")),
    ("antioxidant", ("antioxidant", "anti-oxidant", "irganox", "irgafos", "songnox", "alkanox", "lowinox", "ethanox", "phosphite stabilizer", "phenolic antioxidant")),
    ("fr", ("flame retardant", "fire retardant", "halogen free", "halogen-free", "exolit", "saytex", "melapur", "firemaster", "reofos", "fyrolflex")),
    ("ob", ("optical brightener", "fluorescent brightener", "fluorescent whitening", "whitening agent", "uvitex")),
    ("nucleating", ("nucleating agent", "clarifier", "clarifying agent", "millad")),
    ("rubber", ("rubber antioxidant", "rubber accelerator", "antidegradant", "vulcanization accelerator")),
    ("inhibitor", ("polymerization inhibitor", "tempo")),
)

HS6_DEFAULT_CATEGORY: dict[str, str] = {
    "291829": "antioxidant",
    "292029": "antioxidant",
    "292090": "antioxidant",
    "293090": "antioxidant",
    "290719": "antioxidant",
    "290729": "antioxidant",
    "292429": "antioxidant",
    "292800": "antioxidant",
    "381239": "antioxidant",
    "291450": "uv",
    "293399": "uv",
    "292690": "uv",
    "293339": "hals",
    "293369": "hals",
    "390799": "hals",
    "391190": "hals",
    "283539": "fr",
    "293149": "fr",
    "293190": "fr",
    "291990": "fr",
    "290399": "fr",
    "390390": "fr",
    "290930": "fr",
    "292519": "fr",
    "320420": "ob",
    "293299": "nucleating",
    "292151": "rubber",
    "381231": "rubber",
    "293420": "rubber",
}

# Column alias dictionary for Tendata (CN + EN) and generic trade exports
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "trade_date": (
        "交易日期", "日期", "到港日期", "装船日期", "报关日期", "进出口日期", "时间",
        "date", "trade date", "arrival date", "shipment date", "bill date", "customs date",
    ),
    "buyer_raw": (
        "采购商", "进口商", "收货人", "买方", "采购商名称", "进口商名称", "收货人名称",
        "importer", "importer name", "consignee", "consignee name", "buyer", "buyer name",
    ),
    "buyer_country": (
        "采购商国家", "进口商国家", "目的国", "目的国家", "收货国", "进口国", "目的国/地区",
        "importer country", "destination country", "buyer country", "consignee country", "country of destination",
    ),
    "seller_raw": (
        "供应商", "出口商", "发货人", "卖方", "供应商名称", "出口商名称", "发货人名称",
        "exporter", "exporter name", "shipper", "shipper name", "supplier", "supplier name", "seller",
    ),
    "seller_country": (
        "供应商国家", "出口商国家", "起运国", "原产国", "出口国", "来源国", "原产地",
        "exporter country", "origin country", "country of origin", "supplier country", "shipper country",
    ),
    "hs_code": (
        "hs编码", "海关编码", "税号", "商品编码", "hs", "hs code", "hscode", "tariff code", "hts",
    ),
    "product_desc": (
        "产品描述", "商品描述", "品名", "英文品名", "货物描述", "产品名称", "商品名称",
        "product description", "goods description", "description", "product", "product name", "item description",
    ),
    "weight_net": (
        "净重", "净重(kg)", "净重（kg）", "重量", "重量(kg)", "重量（kg）", "公斤数",
        "net weight", "net weight(kg)", "net wt", "weight", "weight(kg)", "weight kg", "kg",
    ),
    "weight_gross": (
        "毛重", "毛重(kg)", "毛重（kg）", "gross weight", "gross weight(kg)", "gross wt",
    ),
    "weight_unit": (
        "重量单位", "weight unit", "wt unit", "uqc",
    ),
    "value_usd": (
        "金额", "总金额", "成交金额", "金额(usd)", "美元金额", "fob金额", "cif金额", "贸易额",
        "value", "total value", "amount", "amount usd", "value usd", "fob usd", "cif usd", "fob value", "cif value",
    ),
    "unit_price": (
        "单价", "单价(usd)", "美元单价", "unit price", "price", "unit value", "usd/kg",
    ),
    "transport_mode": (
        "运输方式", "贸易运输方式", "运输", "mode of transport", "transport mode", "shipping mode", "mot",
    ),
    "qty_text": (
        "数量", "件数", "包装", "数量单位", "quantity", "packages", "pkgs", "qty",
    ),
    "port_loading": (
        "起运港", "装货港", "出口港", "port of loading", "loading port", "pol", "origin port",
    ),
    "port_unloading": (
        "目的港", "卸货港", "进口港", "port of unloading", "unloading port", "pod", "destination port",
    ),
    "bl_no": (
        "提单号", "报关单号", "单证号", "bill of lading", "b/l no", "bl no", "bl number", "bill no", "declaration no",
    ),
}


# ---------------------------------------------------------------------------
# Schema installation (PostgreSQL + SQLite portable)
# ---------------------------------------------------------------------------
def ensure_tables(conn) -> None:
    dialect = DB_ACCESS.db_dialect(conn)
    cache_key = f"{dialect}:{id(conn) if dialect != 'postgresql' else 'pg'}"
    with _SCHEMA_READY_LOCK:
        if dialect == "postgresql" and cache_key in _SCHEMA_READY_KEYS:
            return

    skip_ddl = False
    if dialect == "postgresql":
        # Least-privilege crm_app has DML only; when migrator has already installed
        # the 6 customs_radar_* tables, skip CREATE TABLE/INDEX cleanly.
        chk = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = ?",
            ("customs_radar_settings",),
        ).fetchone()
        if chk and int(chk[0] or 0) > 0:
            skip_ddl = True

    pk_auto = "BIGSERIAL PRIMARY KEY" if dialect == "postgresql" else "INTEGER PRIMARY KEY AUTOINCREMENT"

    stmts = (
        """CREATE TABLE IF NOT EXISTS customs_radar_batches (
            batch_id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            file_sha256 TEXT NOT NULL,
            source_format TEXT NOT NULL,
            uploaded_by TEXT NOT NULL DEFAULT 'alex',
            uploaded_at TEXT NOT NULL,
            raw_rows INTEGER NOT NULL DEFAULT 0,
            inserted_rows INTEGER NOT NULL DEFAULT 0,
            duplicate_rows INTEGER NOT NULL DEFAULT 0,
            forwarder_rows INTEGER NOT NULL DEFAULT 0,
            noise_rows INTEGER NOT NULL DEFAULT 0,
            excluded_country_rows INTEGER NOT NULL DEFAULT 0,
            min_trade_date TEXT,
            max_trade_date TEXT,
            column_map_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'completed'
        )""",
        f"""CREATE TABLE IF NOT EXISTS customs_radar_shipments (
            id {pk_auto},
            batch_id TEXT NOT NULL,
            dedup_hash TEXT NOT NULL UNIQUE,
            trade_date TEXT NOT NULL,
            trade_month TEXT NOT NULL,
            buyer_raw TEXT NOT NULL,
            buyer_norm TEXT NOT NULL,
            buyer_display TEXT NOT NULL,
            buyer_country TEXT NOT NULL DEFAULT '',
            seller_raw TEXT NOT NULL,
            seller_norm TEXT NOT NULL,
            seller_display TEXT NOT NULL,
            seller_country TEXT NOT NULL DEFAULT '',
            seller_tier TEXT NOT NULL DEFAULT 'other',
            hs_code TEXT NOT NULL DEFAULT '',
            hs6 TEXT NOT NULL DEFAULT '',
            product_desc TEXT NOT NULL DEFAULT '',
            matched_category TEXT NOT NULL DEFAULT 'unmatched',
            matched_grades_json TEXT NOT NULL DEFAULT '[]',
            weight_kg REAL,
            value_usd REAL,
            unit_price_usd_kg REAL,
            transport_mode TEXT NOT NULL DEFAULT 'unknown',
            qty_text TEXT NOT NULL DEFAULT '',
            port_loading TEXT NOT NULL DEFAULT '',
            port_unloading TEXT NOT NULL DEFAULT '',
            bl_no TEXT NOT NULL DEFAULT '',
            is_forwarder INTEGER NOT NULL DEFAULT 0,
            is_noise INTEGER NOT NULL DEFAULT 0,
            is_excluded_country INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX IF NOT EXISTS idx_cr_ship_buyer_date ON customs_radar_shipments(buyer_norm, trade_date)",
        "CREATE INDEX IF NOT EXISTS idx_cr_ship_seller_date ON customs_radar_shipments(seller_norm, trade_date)",
        "CREATE INDEX IF NOT EXISTS idx_cr_ship_country_month ON customs_radar_shipments(buyer_country, trade_month)",
        "CREATE INDEX IF NOT EXISTS idx_cr_ship_batch ON customs_radar_shipments(batch_id)",
        "CREATE INDEX IF NOT EXISTS idx_cr_ship_active ON customs_radar_shipments(is_forwarder, is_noise, is_excluded_country, buyer_norm)",
        """CREATE TABLE IF NOT EXISTS customs_radar_buyer_rollups (
            buyer_norm TEXT PRIMARY KEY,
            buyer_display TEXT NOT NULL,
            buyer_country TEXT NOT NULL DEFAULT '',
            shipment_count INTEGER NOT NULL DEFAULT 0,
            supplier_count INTEGER NOT NULL DEFAULT 0,
            first_date TEXT,
            last_date TEXT,
            total_weight_kg REAL NOT NULL DEFAULT 0,
            total_value_usd REAL NOT NULL DEFAULT 0,
            est_annual_tons REAL NOT NULL DEFAULT 0,
            size_band TEXT NOT NULL DEFAULT 'micro',
            categories_json TEXT NOT NULL DEFAULT '[]',
            grades_json TEXT NOT NULL DEFAULT '[]',
            score_total REAL NOT NULL DEFAULT 0,
            score_trial REAL NOT NULL DEFAULT 0,
            score_drop REAL NOT NULL DEFAULT 0,
            score_growth REAL NOT NULL DEFAULT 0,
            score_high_price REAL NOT NULL DEFAULT 0,
            primary_signal TEXT NOT NULL DEFAULT 'normal',
            signal_flags_json TEXT NOT NULL DEFAULT '[]',
            signal_metrics_json TEXT NOT NULL DEFAULT '{}',
            sparkline_12m_json TEXT NOT NULL DEFAULT '[]',
            recomputed_at TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_cr_rollup_score ON customs_radar_buyer_rollups(score_total DESC, est_annual_tons DESC)",
        "CREATE INDEX IF NOT EXISTS idx_cr_rollup_signal ON customs_radar_buyer_rollups(primary_signal, score_total DESC)",
        """CREATE TABLE IF NOT EXISTS customs_radar_buyer_marks (
            buyer_norm TEXT PRIMARY KEY,
            mark_status TEXT NOT NULL DEFAULT 'normal',
            note TEXT NOT NULL DEFAULT '',
            alias_of TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT 'alex',
            updated_at TEXT NOT NULL
        )""",
        f"""CREATE TABLE IF NOT EXISTS customs_radar_blocklist (
            id {pk_auto},
            kind TEXT NOT NULL,
            pattern TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'manual',
            created_by TEXT NOT NULL DEFAULT 'system',
            created_at TEXT NOT NULL,
            UNIQUE(kind, pattern)
        )""",
        """CREATE TABLE IF NOT EXISTS customs_radar_settings (
            id INTEGER PRIMARY KEY,
            config_json TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT 'system',
            updated_at TEXT NOT NULL
        )""",
    )
    if not skip_ddl:
        for sql in stmts:
            conn.execute(sql)

    ts = now_str()
    conn.execute(
        """INSERT INTO customs_radar_settings (id, config_json, updated_by, updated_at)
           VALUES (1, ?, 'system', ?)
           ON CONFLICT(id) DO NOTHING""",
        (json.dumps(DEFAULT_SETTINGS, ensure_ascii=False), ts),
    )

    for pat in SEED_FORWARDER_PATTERNS:
        conn.execute(
            """INSERT INTO customs_radar_blocklist (kind, pattern, source, created_by, created_at)
               VALUES ('forwarder_name', ?, 'seed', 'system', ?)
               ON CONFLICT(kind, pattern) DO NOTHING""",
            (pat.strip().lower(), ts),
        )
    for pat in SEED_NOISE_PATTERNS:
        conn.execute(
            """INSERT INTO customs_radar_blocklist (kind, pattern, source, created_by, created_at)
               VALUES ('noise_keyword', ?, 'seed', 'system', ?)
               ON CONFLICT(kind, pattern) DO NOTHING""",
            (pat.strip().lower(), ts),
        )

    if dialect == "postgresql":
        with _SCHEMA_READY_LOCK:
            _SCHEMA_READY_KEYS.add(cache_key)


# ---------------------------------------------------------------------------
# Normalization & Parsing Helpers
# ---------------------------------------------------------------------------
def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return " ".join(str(val).replace("\r", " ").replace("\n", " ").split()).strip()


def normalize_country(raw: Any) -> str:
    txt = _clean_text(raw)
    if not txt:
        return ""
    key = re.sub(r"[\(\)\[\],\.]+", " ", txt.lower())
    key = " ".join(key.split())
    if key in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[key]
    for alias, canonical in COUNTRY_ALIASES.items():
        if len(alias) >= 4 and alias in key:
            return canonical
    return txt.title() if txt.isascii() else txt


def normalize_company_name(raw: Any) -> tuple[str, str]:
    display = _clean_text(raw)
    if not display:
        return "", ""
    s = display.upper()
    s = re.sub(r"[,\.;:\(\)\[\]\"'`/\\&]+", " ", s)
    s = LEGAL_SUFFIX_RE.sub(" ", s)
    s = re.sub(r"[^A-Z0-9\u4e00-\u9fff\uac00-\ud7af]+", " ", s)
    norm = " ".join(s.split()).strip()
    if not norm:
        norm = re.sub(r"\s+", " ", display.upper()).strip()
    return norm, display


def parse_date_str(val: Any) -> str | None:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)) and 20000 < float(val) < 70000:
        # Excel serial date (1900 epoch)
        try:
            dt = datetime(1899, 12, 30) + timedelta(days=int(float(val)))
            return dt.strftime("%Y-%m-%d")
        except Exception as exc:
            _rate_limited_warn("customs_radar: excel serial date parse warning: %s", exc)
    txt = _clean_text(val)
    if not txt:
        return None
    # Strip trailing time
    head = txt.split(" ")[0].replace(".", "-").replace("/", "-")
    m_ymd = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", head)
    if m_ymd:
        y, mo, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        if 2000 <= y <= 2035 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_compact = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", head)
    if m_compact:
        y, mo, d = int(m_compact.group(1)), int(m_compact.group(2)), int(m_compact.group(3))
        if 2000 <= y <= 2035 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_dmy = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", head)
    if m_dmy:
        a, b, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if 2000 <= y <= 2035:
            if a > 12 and 1 <= b <= 12:
                return f"{y:04d}-{b:02d}-{a:02d}"
            if b > 12 and 1 <= a <= 12:
                return f"{y:04d}-{a:02d}-{b:02d}"
            if 1 <= a <= 12 and 1 <= b <= 31:
                return f"{y:04d}-{b:02d}-{a:02d}" if a <= 31 and b <= 12 else f"{y:04d}-{a:02d}-{b:02d}"
    for fmt in ("%b-%d-%Y", "%d-%b-%Y", "%Y年%m月%d日"):
        try:
            return datetime.strptime(head, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_number(val: Any) -> tuple[float | None, str]:
    if val is None or val == "":
        return None, ""
    if isinstance(val, (int, float)) and math.isfinite(float(val)):
        return float(val), ""
    txt = _clean_text(val)
    if not txt:
        return None, ""
    cleaned = txt.replace(",", "").replace("$", "").replace("USD", "").replace("US$", "").strip()
    m = re.search(r"([-+]?\d+(?:\.\d+)?)\s*([A-Za-z\u4e00-\u9fff/%]*)", cleaned)
    if not m:
        return None, ""
    try:
        num = float(m.group(1))
    except ValueError:
        return None, ""
    if not math.isfinite(num):
        return None, ""
    return num, m.group(2).strip().lower()


def normalize_weight_kg(raw_net: Any, raw_gross: Any, raw_unit: Any) -> float | None:
    num, embedded_unit = parse_number(raw_net)
    if num is None or num <= 0:
        num, embedded_unit = parse_number(raw_gross)
    if num is None or num <= 0:
        return None
    unit = (_clean_text(raw_unit).lower() or embedded_unit or "kg").strip()
    if unit in ("mt", "mts", "t", "ton", "tons", "tonne", "tonnes", "吨", "公吨"):
        return round(num * 1000.0, 3)
    if unit in ("lb", "lbs", "pound", "pounds"):
        return round(num * 0.453592, 3)
    if unit in ("g", "gm", "gram", "grams", "克"):
        return round(num / 1000.0, 4)
    return round(num, 3)


def normalize_transport_mode(raw: Any) -> str:
    txt = _clean_text(raw).lower()
    if not txt:
        return "unknown"
    if any(tok in txt for tok in ("air", "空运", "航空", "courier", "express")):
        return "air"
    if any(tok in txt for tok in ("sea", "ocean", "vessel", "maritime", "海运", "水运", "container", "lcl", "fcl")):
        return "sea"
    if any(tok in txt for tok in ("land", "truck", "road", "rail", "陆运", "公路", "铁路")):
        return "land"
    return "unknown"


def classify_seller_tier(seller_norm: str) -> str:
    low = f" {seller_norm.lower()} "
    if any(tok in low for tok in TIER1_GLOBAL_SELLERS):
        return "tier1_global"
    if any(tok in low for tok in ASIA_PEER_SELLERS):
        return "asia_peer"
    return "other"


def classify_product(hs_code: str, desc: str, noise_patterns: list[str]) -> tuple[str, list[str], bool]:
    low = f" {_clean_text(desc).lower()} "
    hs_digits = re.sub(r"\D+", "", str(hs_code or ""))
    hs6 = hs_digits[:6]

    matched_grades: list[str] = []
    matched_cats: list[str] = []
    for cat, grade, pats in GRADE_RULES:
        if any(p in low for p in pats):
            if grade not in matched_grades:
                matched_grades.append(grade)
            if cat not in matched_cats:
                matched_cats.append(cat)

    if not matched_cats:
        for cat, pats in CATEGORY_KEYWORDS:
            if any(p in low for p in pats):
                matched_cats.append(cat)
                break

    # Noise check: if PVC/plasticizer noise hit and NO explicit grade matched
    is_noise = False
    if not matched_grades and any(pat in low for pat in noise_patterns):
        is_noise = True

    if matched_cats:
        category = matched_cats[0]
    elif hs6 in HS6_DEFAULT_CATEGORY and not is_noise:
        category = HS6_DEFAULT_CATEGORY[hs6]
    else:
        category = "unmatched"

    return category, matched_grades[:8], is_noise


def is_forwarder_entity(raw_name: str, norm_name: str, forwarder_patterns: list[str]) -> bool:
    if not norm_name or len(norm_name) < 2:
        return True
    low = f" {_clean_text(raw_name).lower()} {norm_name.lower()} "
    return any(pat in low for pat in forwarder_patterns)


# ---------------------------------------------------------------------------
# File Reading & Smart Column Auto-Mapping (xlsx via openpyxl + csv via stdlib)
# ---------------------------------------------------------------------------
def _score_header_row(row_vals: list[str]) -> tuple[int, dict[str, int]]:
    mapping: dict[str, int] = {}
    score = 0
    for idx, raw_cell in enumerate(row_vals):
        h = _clean_text(raw_cell).lower().replace("_", " ")
        if not h or len(h) > 60:
            continue
        for field, aliases in COLUMN_ALIASES.items():
            if field in mapping:
                continue
            if h in aliases:
                mapping[field] = idx
                score += 4
                break
            if any(a == h or (len(a) >= 4 and a in h) for a in aliases):
                mapping[field] = idx
                score += 2
                break
    return score, mapping


def _extract_raw_rows(filename: str, content_bytes: bytes) -> tuple[str, list[list[Any]]]:
    lower_name = (filename or "").lower().strip()
    if lower_name.endswith(".xls") and not lower_name.endswith(".xlsx"):
        # Check whether it's actually zipped xlsx or legacy OLE2 BIFF
        if not content_bytes[:4] == b"PK\x03\x04":
            raise ValueError("暂不支持旧版二进制 .xls 文件，请在 Excel/WPS 中另存为 .xlsx 或 .csv 后重新上传。")

    if lower_name.endswith(".xlsx") or content_bytes[:4] == b"PK\x03\x04":
        wb = load_workbook(io.BytesIO(content_bytes), read_only=True, data_only=True)
        try:
            ws = wb.active
            rows = [list(r) for r in ws.iter_rows(values_only=True)] if ws is not None else []
        finally:
            wb.close()
        return "tendata_xlsx", rows

    # CSV fallback (UTF-8-sig -> GB18030 -> Latin-1)
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = content_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("无法识别 CSV 文件编码，请另存为 UTF-8 CSV 或 .xlsx。")
    sample = text[:4096]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "\t" if sample.count("\t") > sample.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return "tendata_csv", [list(r) for r in reader]


def decode_upload_bytes(content_b64: str) -> bytes:
    raw = (content_b64 or "").strip()
    if "," in raw and raw.lower().startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        return base64.b64decode(raw, validate=False)
    except Exception as exc:
        raise ValueError(f"文件内容解码失败: {exc}") from exc


def preview_upload(filename: str, content_bytes: bytes) -> dict[str, Any]:
    if not content_bytes:
        raise ValueError("上传文件为空。")
    if len(content_bytes) > 40 * 1024 * 1024:
        raise ValueError("单文件大小超过 40MB 上限，请按品类或年份拆分为多个文件上传。")

    source_format, all_rows = _extract_raw_rows(filename, content_bytes)
    non_empty = [r for r in all_rows if any(_clean_text(c) for c in r)]
    if not non_empty:
        raise ValueError("文件中未检测到任何数据行。")

    # Scan first 12 rows to locate the true header row (Tendata often puts title/filter banners on rows 1-3)
    best_idx = 0
    best_score = -1
    best_map: dict[str, int] = {}
    scan_limit = min(12, len(non_empty))
    for i in range(scan_limit):
        row_strs = [_clean_text(c) for c in non_empty[i]]
        sc, mp = _score_header_row(row_strs)
        if sc > best_score:
            best_score = sc
            best_idx = i
            best_map = mp

    headers = [_clean_text(c) or f"列{idx + 1}" for idx, c in enumerate(non_empty[best_idx])]
    data_rows = non_empty[best_idx + 1:]
    sample_rows = [
        [_clean_text(row[i]) if i < len(row) else "" for i in range(len(headers))]
        for row in data_rows[:10]
    ]

    missing_required = [
        f for f in ("trade_date", "buyer_raw", "seller_raw")
        if f not in best_map
    ]
    return {
        "ok": True,
        "filename": filename,
        "source_format": source_format,
        "file_sha256": hashlib.sha256(content_bytes).hexdigest(),
        "header_row_index": best_idx,
        "total_data_rows": len(data_rows),
        "headers": headers,
        "suggested_map": best_map,
        "missing_required": missing_required,
        "sample_rows": sample_rows,
    }


# ---------------------------------------------------------------------------
# Settings & Blocklist Helpers
# ---------------------------------------------------------------------------
def get_settings(conn) -> dict[str, Any]:
    ensure_tables(conn)
    row = conn.execute("SELECT config_json FROM customs_radar_settings WHERE id = 1").fetchone()
    merged = dict(DEFAULT_SETTINGS)
    if row and row["config_json"]:
        try:
            loaded = json.loads(row["config_json"])
            if isinstance(loaded, dict):
                merged.update(loaded)
        except Exception as exc:
            _rate_limited_warn("customs_radar: invalid settings json: %s", exc)
    return merged


def _load_blocklists(conn) -> tuple[list[str], list[str]]:
    rows = conn.execute("SELECT kind, pattern FROM customs_radar_blocklist").fetchall()
    fwd: list[str] = []
    noise: list[str] = []
    for r in rows:
        pat = str(r["pattern"] or "").strip().lower()
        if not pat:
            continue
        if r["kind"] == "forwarder_name":
            fwd.append(pat)
        elif r["kind"] == "noise_keyword":
            noise.append(pat)
    return fwd, noise


# ---------------------------------------------------------------------------
# Commit Upload + Recompute Anomaly Engine
# ---------------------------------------------------------------------------
def commit_upload(
    conn,
    *,
    filename: str,
    content_bytes: bytes,
    column_map: dict[str, int] | None = None,
    header_row_index: int | None = None,
    uploaded_by: str = "alex",
) -> dict[str, Any]:
    ensure_tables(conn)
    with _STATS_LOCK:
        _STATS["import_runs"] += 1
    try:
        prev = preview_upload(filename, content_bytes)
        source_format, all_rows = _extract_raw_rows(filename, content_bytes)
        non_empty = [r for r in all_rows if any(_clean_text(c) for c in r)]
        hdr_idx = int(header_row_index) if header_row_index is not None else int(prev["header_row_index"])
        if hdr_idx < 0 or hdr_idx >= len(non_empty):
            raise ValueError("表头行索引超出范围。")

        col_map = dict(prev["suggested_map"])
        if column_map:
            for k, v in column_map.items():
                if v is None or v == "" or int(v) < 0:
                    col_map.pop(k, None)
                else:
                    col_map[k] = int(v)

        for req in ("trade_date", "buyer_raw"):
            if req not in col_map:
                raise ValueError(f"缺少必要列映射：{req}（请确认交易日期和采购商列）")

        fwd_patterns, noise_patterns = _load_blocklists(conn)
        data_rows = non_empty[hdr_idx + 1:]
        batch_id = f"CRB-{datetime.now(_BJ_TZ).strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        ts = now_str()

        def cell(row: list[Any], field: str) -> Any:
            idx = col_map.get(field)
            if idx is None or idx < 0 or idx >= len(row):
                return None
            return row[idx]

        raw_count = 0
        inserted = 0
        duplicates = 0
        forwarder_cnt = 0
        noise_cnt = 0
        excluded_cnt = 0
        min_date: str | None = None
        max_date: str | None = None

        for row in data_rows:
            if not any(_clean_text(c) for c in row):
                continue
            raw_count += 1
            tdate = parse_date_str(cell(row, "trade_date"))
            buyer_norm, buyer_display = normalize_company_name(cell(row, "buyer_raw"))
            if not tdate or not buyer_norm:
                continue

            seller_norm, seller_display = normalize_company_name(cell(row, "seller_raw"))
            if not seller_norm:
                seller_norm, seller_display = "UNKNOWN SUPPLIER", "Unknown Supplier"

            buyer_country = normalize_country(cell(row, "buyer_country"))
            seller_country = normalize_country(cell(row, "seller_country"))
            hs_raw = _clean_text(cell(row, "hs_code"))
            hs_digits = re.sub(r"\D+", "", hs_raw)
            hs6 = hs_digits[:6]
            desc = _clean_text(cell(row, "product_desc"))

            weight_kg = normalize_weight_kg(
                cell(row, "weight_net"),
                cell(row, "weight_gross"),
                cell(row, "weight_unit"),
            )
            value_usd, _ = parse_number(cell(row, "value_usd"))
            if value_usd is not None and value_usd <= 0:
                value_usd = None

            unit_price, _ = parse_number(cell(row, "unit_price"))
            if (unit_price is None or unit_price <= 0) and value_usd and weight_kg and weight_kg > 0:
                unit_price = value_usd / weight_kg
            if unit_price is not None and not (0.2 <= unit_price <= 200.0):
                unit_price = None
            elif unit_price is not None:
                unit_price = round(unit_price, 4)

            transport = normalize_transport_mode(cell(row, "transport_mode"))
            qty_text = _clean_text(cell(row, "qty_text"))[:80]
            pol = _clean_text(cell(row, "port_loading"))[:80]
            pod = _clean_text(cell(row, "port_unloading"))[:80]
            bl_no = _clean_text(cell(row, "bl_no"))[:80]

            # Idempotent dedup hash (seamless 30-day overlap re-exports)
            if bl_no:
                dedup_src = f"BL|{bl_no.upper()}|{tdate}|{buyer_norm}|{hs6}|{round(weight_kg or 0, 1)}"
            else:
                dedup_src = f"ROW|{tdate}|{buyer_norm}|{seller_norm}|{hs6}|{round(weight_kg or 0, 1)}|{round(value_usd or 0, 1)}"
            dedup_hash = hashlib.sha256(dedup_src.encode("utf-8")).hexdigest()[:32]

            is_fwd = 1 if is_forwarder_entity(buyer_display, buyer_norm, fwd_patterns) else 0
            is_excl = 1 if (buyer_country in HARD_EXCLUDED_COUNTRIES or seller_country in HARD_EXCLUDED_COUNTRIES) else 0
            cat, grades, is_noise_bool = classify_product(hs_digits, desc, noise_patterns)
            is_noise = 1 if is_noise_bool else 0
            seller_tier = classify_seller_tier(seller_norm)

            cur = conn.execute(
                """INSERT INTO customs_radar_shipments (
                    batch_id, dedup_hash, trade_date, trade_month,
                    buyer_raw, buyer_norm, buyer_display, buyer_country,
                    seller_raw, seller_norm, seller_display, seller_country, seller_tier,
                    hs_code, hs6, product_desc, matched_category, matched_grades_json,
                    weight_kg, value_usd, unit_price_usd_kg, transport_mode,
                    qty_text, port_loading, port_unloading, bl_no,
                    is_forwarder, is_noise, is_excluded_country
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?
                ) ON CONFLICT(dedup_hash) DO NOTHING""",
                (
                    batch_id, dedup_hash, tdate, tdate[:7],
                    buyer_display[:200], buyer_norm[:180], buyer_display[:200], buyer_country[:80],
                    seller_display[:200], seller_norm[:180], seller_display[:200], seller_country[:80], seller_tier,
                    hs_digits[:16], hs6, desc[:500], cat, json.dumps(grades, ensure_ascii=False),
                    weight_kg, value_usd, unit_price, transport,
                    qty_text, pol, pod, bl_no,
                    is_fwd, is_noise, is_excl,
                ),
            )
            if cur.rowcount and cur.rowcount > 0:
                inserted += 1
                if is_fwd:
                    forwarder_cnt += 1
                if is_noise:
                    noise_cnt += 1
                if is_excl:
                    excluded_cnt += 1
                if min_date is None or tdate < min_date:
                    min_date = tdate
                if max_date is None or tdate > max_date:
                    max_date = tdate
            else:
                duplicates += 1

        conn.execute(
            """INSERT INTO customs_radar_batches (
                batch_id, filename, file_sha256, source_format, uploaded_by, uploaded_at,
                raw_rows, inserted_rows, duplicate_rows, forwarder_rows, noise_rows,
                excluded_country_rows, min_trade_date, max_trade_date, column_map_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')""",
            (
                batch_id, filename[:200], prev["file_sha256"], source_format, uploaded_by, ts,
                raw_count, inserted, duplicates, forwarder_cnt, noise_cnt,
                excluded_cnt, min_date, max_date, json.dumps(col_map, ensure_ascii=False),
            ),
        )

        recomp = recompute_rollups(conn)
        with _STATS_LOCK:
            _STATS["import_ok"] += 1
            _STATS["last_import_at"] = ts
            _STATS["last_error"] = None

        return {
            "ok": True,
            "batch_id": batch_id,
            "filename": filename,
            "raw_rows": raw_count,
            "inserted_rows": inserted,
            "duplicate_rows": duplicates,
            "forwarder_rows": forwarder_cnt,
            "noise_rows": noise_cnt,
            "excluded_country_rows": excluded_cnt,
            "min_trade_date": min_date,
            "max_trade_date": max_date,
            "rollup_summary": recomp,
        }
    except Exception as exc:
        with _STATS_LOCK:
            _STATS["import_errors"] += 1
            _STATS["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        _rate_limited_warn("customs_radar: import failed (%s): %s", filename, exc)
        raise


def _parse_iso(d: str) -> date:
    return datetime.strptime(d[:10], "%Y-%m-%d").date()


def _month_keys_ending_at(anchor: date, count: int = 12) -> list[str]:
    y, m = anchor.year, anchor.month
    out: list[str] = []
    for _ in range(count):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    out.reverse()
    return out


def _refresh_flags_from_blocklist(conn) -> None:
    """Re-apply current blocklist rules to existing shipments cleanly."""
    fwd_patterns, noise_patterns = _load_blocklists(conn)
    rows = conn.execute(
        "SELECT id, buyer_raw, buyer_norm, hs_code, product_desc, is_forwarder, is_noise FROM customs_radar_shipments"
    ).fetchall()
    for r in rows:
        new_fwd = 1 if is_forwarder_entity(r["buyer_raw"], r["buyer_norm"], fwd_patterns) else 0
        _, _, new_noise_b = classify_product(r["hs_code"], r["product_desc"], noise_patterns)
        new_noise = 1 if new_noise_b else 0
        if new_fwd != int(r["is_forwarder"]) or new_noise != int(r["is_noise"]):
            conn.execute(
                "UPDATE customs_radar_shipments SET is_forwarder = ?, is_noise = ? WHERE id = ?",
                (new_fwd, new_noise, r["id"]),
            )


def recompute_rollups(conn, *, refresh_blocklist: bool = False) -> dict[str, Any]:
    ensure_tables(conn)
    with _STATS_LOCK:
        _STATS["recompute_runs"] += 1
    try:
        if refresh_blocklist:
            _refresh_flags_from_blocklist(conn)

        cfg = get_settings(conn)
        trial_window = int(cfg.get("trial_window_days", 60))
        trial_max_kg = float(cfg.get("trial_max_kg", 1000.0))
        trial_min_hist = int(cfg.get("trial_min_history_shipments", 3))
        drop_silent = int(cfg.get("drop_silent_days", 90))
        drop_pct_thr = float(cfg.get("drop_pct_threshold", 50.0))
        core_min_share = float(cfg.get("core_supplier_min_share", 0.40))
        core_min_ships = int(cfg.get("core_supplier_min_shipments", 3))
        growth_pct_thr = float(cfg.get("growth_pct_threshold", 40.0))
        growth_min_delta = float(cfg.get("growth_min_delta_kg", 2000.0))
        single_share_thr = float(cfg.get("single_supplier_share", 0.80))
        high_price_prem = float(cfg.get("high_price_premium_pct", 15.0))

        # Manual alias map: buyer_norm -> canonical buyer_norm
        alias_map: dict[str, str] = {}
        for m in conn.execute("SELECT buyer_norm, alias_of FROM customs_radar_buyer_marks WHERE alias_of <> ''").fetchall():
            alias_map[m["buyer_norm"]] = m["alias_of"]

        rows = conn.execute(
            """SELECT id, trade_date, trade_month, buyer_norm, buyer_display, buyer_country,
                      seller_norm, seller_display, seller_country, seller_tier,
                      matched_category, matched_grades_json, weight_kg, value_usd,
                      unit_price_usd_kg, transport_mode
               FROM customs_radar_shipments
               WHERE is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0
               ORDER BY trade_date ASC"""
        ).fetchall()

        conn.execute("DELETE FROM customs_radar_buyer_rollups")
        if not rows:
            with _STATS_LOCK:
                _STATS["active_shipments"] = 0
                _STATS["active_buyers"] = 0
                _STATS["last_recompute_at"] = now_str()
            return {"active_shipments": 0, "active_buyers": 0, "signals": {}}

        # Anchor date per country + global fallback (avoids false "drop" due to 3-6 week customs lag)
        country_anchor: dict[str, date] = {}
        global_anchor: date | None = None
        by_buyer: dict[str, list[dict[str, Any]]] = defaultdict(list)

        # Peer median prices by (country, category) and by category
        peer_prices_cc: dict[tuple[str, str], list[float]] = defaultdict(list)
        peer_prices_cat: dict[str, list[float]] = defaultdict(list)

        for r in rows:
            d = dict(r)
            dt = _parse_iso(d["trade_date"])
            d["_dt"] = dt
            ctry = d["buyer_country"] or ""
            if global_anchor is None or dt > global_anchor:
                global_anchor = dt
            if ctry and (ctry not in country_anchor or dt > country_anchor[ctry]):
                country_anchor[ctry] = dt

            raw_bn = str(d["buyer_norm"] or "")
            canon = str(alias_map.get(raw_bn, raw_bn) or raw_bn)
            # Prevent 2-hop chains
            if canon in alias_map and alias_map[canon] != canon:
                canon = str(alias_map[canon] or canon)
            d["_canon_buyer"] = canon
            by_buyer[canon].append(d)

            if d["unit_price_usd_kg"] is not None and d["matched_category"] != "unmatched":
                p = float(d["unit_price_usd_kg"])
                peer_prices_cc[(ctry, d["matched_category"])].append(p)
                peer_prices_cat[d["matched_category"]].append(p)

        median_cc = {k: statistics.median(v) for k, v in peer_prices_cc.items() if len(v) >= 3}
        median_cat = {k: statistics.median(v) for k, v in peer_prices_cat.items() if len(v) >= 3}

        ts = now_str()
        signal_counts: dict[str, int] = defaultdict(int)

        for canon_buyer, ships in by_buyer.items():
            # Pick most frequent display name and country
            disp_counts: dict[str, int] = defaultdict(int)
            ctry_counts: dict[str, int] = defaultdict(int)
            cats: set[str] = set()
            grades: set[str] = set()
            monthly_kg: dict[str, float] = defaultdict(float)
            by_seller: dict[str, list[dict[str, Any]]] = defaultdict(list)

            total_kg = 0.0
            total_usd = 0.0
            for s in ships:
                disp_counts[s["buyer_display"]] += 1
                if s["buyer_country"]:
                    ctry_counts[s["buyer_country"]] += 1
                if s["matched_category"] and s["matched_category"] != "unmatched":
                    cats.add(s["matched_category"])
                try:
                    for g in json.loads(s["matched_grades_json"] or "[]"):
                        grades.add(g)
                except Exception:
                    pass
                w = float(s["weight_kg"] or 0.0)
                total_kg += w
                total_usd += float(s["value_usd"] or 0.0)
                monthly_kg[s["trade_month"]] += w
                by_seller[s["seller_norm"]].append(s)

            buyer_display = max(disp_counts.items(), key=lambda kv: kv[1])[0]
            buyer_country = max(ctry_counts.items(), key=lambda kv: kv[1])[0] if ctry_counts else ""
            anchor = country_anchor.get(buyer_country) or global_anchor or date.today()

            first_dt = ships[0]["_dt"]
            last_dt = ships[-1]["_dt"]
            span_days = max(1, (last_dt - first_dt).days)
            active_years = max(0.5, min(2.5, ((anchor - first_dt).days + 30) / 365.0))
            est_annual_tons = round((total_kg / 1000.0) / active_years, 2) if total_kg > 0 else 0.0
            if est_annual_tons < 5.0:
                size_band = "micro"
            elif est_annual_tons <= 200.0:
                size_band = "smb_sweet"
            else:
                size_band = "large"

            metrics: dict[str, Any] = {}
            flags: list[str] = []

            # 1) Trial LCL / Air small shipment from brand-new supplier (0-40)
            score_trial = 0.0
            if len(ships) >= trial_min_hist and span_days >= 60:
                trial_cutoff = anchor - timedelta(days=trial_window)
                best_trial = None
                for snorm, s_list in by_seller.items():
                    if snorm == "UNKNOWN SUPPLIER":
                        continue
                    s_first = s_list[0]["_dt"]
                    if s_first >= trial_cutoff:
                        # Brand new supplier within window!
                        for item in s_list:
                            w = float(item["weight_kg"] or 0.0)
                            is_air = item["transport_mode"] == "air"
                            is_small = (w > 0 and w <= trial_max_kg)
                            if is_air or is_small:
                                sc = 40.0 if (is_air or (w > 0 and w <= trial_max_kg * 0.5)) else 30.0
                                if best_trial is None or sc > best_trial["score"]:
                                    best_trial = {
                                        "score": sc,
                                        "seller": item["seller_display"],
                                        "weight_kg": round(w, 1),
                                        "days_ago": (anchor - item["_dt"]).days,
                                        "air": is_air,
                                    }
                if best_trial:
                    score_trial = best_trial["score"]
                    flags.append("trial_lcl")
                    metrics["trial"] = {
                        "seller": best_trial["seller"],
                        "weight_kg": best_trial["weight_kg"],
                        "days_ago": best_trial["days_ago"],
                        "air": best_trial["air"],
                    }

            # 2) Core supplier drop / silence (0-35)
            score_drop = 0.0
            if span_days >= 150 and len(ships) >= core_min_ships + 1:
                recent_cut = anchor - timedelta(days=drop_silent)
                prior_cut = recent_cut - timedelta(days=365)
                buyer_recent_180 = sum(1 for s in ships if s["_dt"] >= anchor - timedelta(days=180))
                if buyer_recent_180 > 0:
                    best_drop = None
                    denom_total = total_kg if total_kg > 0 else float(len(ships))
                    for snorm, s_list in by_seller.items():
                        if snorm == "UNKNOWN SUPPLIER" or len(s_list) < core_min_ships:
                            continue
                        s_kg = sum(float(x["weight_kg"] or 0.0) for x in s_list)
                        share = (s_kg / denom_total) if total_kg > 0 else (len(s_list) / len(ships))
                        if share < core_min_share:
                            continue
                        prior_items = [x for x in s_list if prior_cut <= x["_dt"] < recent_cut]
                        if len(prior_items) < 2:
                            continue
                        recent_items = [x for x in s_list if x["_dt"] >= recent_cut]
                        prior_months = max(1.0, ((recent_cut - prior_items[0]["_dt"]).days + 15) / 30.0)
                        prior_monthly_kg = sum(float(x["weight_kg"] or 1.0) for x in prior_items) / prior_months
                        recent_monthly_kg = sum(float(x["weight_kg"] or 1.0) for x in recent_items) / max(1.0, drop_silent / 30.0)
                        silent_days = (anchor - s_list[-1]["_dt"]).days
                        if not recent_items and silent_days >= drop_silent:
                            sc = 35.0
                            drop_pct = 100.0
                        elif prior_monthly_kg > 0:
                            drop_pct = (1.0 - recent_monthly_kg / prior_monthly_kg) * 100.0
                            if drop_pct >= drop_pct_thr:
                                sc = round(min(32.0, 20.0 + (drop_pct - drop_pct_thr) * 0.25), 1)
                            else:
                                continue
                        else:
                            continue
                        if best_drop is None or sc > best_drop["score"]:
                            best_drop = {
                                "score": sc,
                                "seller": s_list[-1]["seller_display"],
                                "share_pct": round(share * 100.0, 1),
                                "drop_pct": round(drop_pct, 1),
                                "silent_days": silent_days,
                            }
                    if best_drop:
                        score_drop = best_drop["score"]
                        flags.append("supplier_drop")
                        metrics["drop"] = {
                            "seller": best_drop["seller"],
                            "share_pct": best_drop["share_pct"],
                            "drop_pct": best_drop["drop_pct"],
                            "silent_days": best_drop["silent_days"],
                        }

            # 3) Significant volume growth (0-15)
            score_growth = 0.0
            cut_180 = anchor - timedelta(days=180)
            cut_360 = anchor - timedelta(days=360)
            kg_recent_180 = sum(float(s["weight_kg"] or 0.0) for s in ships if s["_dt"] >= cut_180)
            kg_prev_180 = sum(float(s["weight_kg"] or 0.0) for s in ships if cut_360 <= s["_dt"] < cut_180)
            if kg_prev_180 > 0 and (kg_recent_180 - kg_prev_180) >= growth_min_delta:
                g_pct = ((kg_recent_180 - kg_prev_180) / kg_prev_180) * 100.0
                if g_pct >= growth_pct_thr:
                    score_growth = round(min(15.0, 8.0 + (g_pct - growth_pct_thr) * 0.12), 1)
                    flags.append("volume_growth")
                    metrics["growth"] = {
                        "growth_pct": round(g_pct, 1),
                        "delta_tons": round((kg_recent_180 - kg_prev_180) / 1000.0, 2),
                    }

            # 4) High-price & single-supplier dependency (0-10)
            score_high_price = 0.0
            if by_seller:
                denom_total = total_kg if total_kg > 0 else float(len(ships))
                top_seller_norm, top_seller_list = max(
                    by_seller.items(),
                    key=lambda kv: sum(float(x["weight_kg"] or 0.0) for x in kv[1]) if total_kg > 0 else len(kv[1]),
                )
                top_val = sum(float(x["weight_kg"] or 0.0) for x in top_seller_list) if total_kg > 0 else float(len(top_seller_list))
                top_share = top_val / denom_total if denom_total > 0 else 0.0
                top_tier = top_seller_list[-1]["seller_tier"]

                recent_priced = [
                    s for s in ships
                    if s["_dt"] >= cut_360 and s["unit_price_usd_kg"] is not None and s["matched_category"] != "unmatched"
                ]
                prem_pct = None
                buyer_avg_price = None
                peer_med = None
                if recent_priced:
                    main_cat = max(
                        defaultdict(int, {c: sum(1 for x in recent_priced if x["matched_category"] == c) for c in {x["matched_category"] for x in recent_priced}}).items(),
                        key=lambda kv: kv[1],
                    )[0]
                    cat_priced = [x for x in recent_priced if x["matched_category"] == main_cat]
                    buyer_avg_price = statistics.mean([float(x["unit_price_usd_kg"]) for x in cat_priced])
                    peer_med = median_cc.get((buyer_country, main_cat)) or median_cat.get(main_cat)
                    if peer_med and peer_med > 0:
                        prem_pct = ((buyer_avg_price - peer_med) / peer_med) * 100.0

                if top_share >= single_share_thr and top_seller_norm != "UNKNOWN SUPPLIER":
                    if prem_pct is not None and prem_pct >= high_price_prem:
                        score_high_price = 10.0 if top_tier == "tier1_global" else 8.0
                    elif top_tier == "tier1_global" and len(ships) >= 3:
                        score_high_price = 6.0
                    if score_high_price > 0:
                        flags.append("high_price_single")
                        metrics["high_price"] = {
                            "seller": top_seller_list[-1]["seller_display"],
                            "share_pct": round(top_share * 100.0, 1),
                            "tier": top_tier,
                            "avg_price": round(buyer_avg_price, 2) if buyer_avg_price else None,
                            "peer_median": round(peer_med, 2) if peer_med else None,
                            "premium_pct": round(prem_pct, 1) if prem_pct is not None else None,
                        }

            score_total = round(min(100.0, score_trial + score_drop + score_growth + score_high_price), 1)
            if score_trial >= max(score_drop, score_growth, score_high_price) and score_trial > 0:
                primary_signal = "trial_lcl"
            elif score_drop >= max(score_trial, score_growth, score_high_price) and score_drop > 0:
                primary_signal = "supplier_drop"
            elif score_growth >= max(score_trial, score_drop, score_high_price) and score_growth > 0:
                primary_signal = "volume_growth"
            elif score_high_price > 0:
                primary_signal = "high_price_single"
            else:
                primary_signal = "normal"

            signal_counts[primary_signal] += 1
            months_12 = _month_keys_ending_at(anchor, 12)
            sparkline = [{"m": mk, "kg": round(monthly_kg.get(mk, 0.0), 1)} for mk in months_12]

            conn.execute(
                """INSERT INTO customs_radar_buyer_rollups (
                    buyer_norm, buyer_display, buyer_country,
                    shipment_count, supplier_count, first_date, last_date,
                    total_weight_kg, total_value_usd, est_annual_tons, size_band,
                    categories_json, grades_json,
                    score_total, score_trial, score_drop, score_growth, score_high_price,
                    primary_signal, signal_flags_json, signal_metrics_json,
                    sparkline_12m_json, recomputed_at
                ) VALUES (
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?
                )""",
                (
                    canon_buyer, buyer_display, buyer_country,
                    len(ships), len(by_seller), first_dt.isoformat(), last_dt.isoformat(),
                    round(total_kg, 2), round(total_usd, 2), est_annual_tons, size_band,
                    json.dumps(sorted(cats), ensure_ascii=False),
                    json.dumps(sorted(grades)[:12], ensure_ascii=False),
                    score_total, score_trial, score_drop, score_growth, score_high_price,
                    primary_signal,
                    json.dumps(flags, ensure_ascii=False),
                    json.dumps(metrics, ensure_ascii=False),
                    json.dumps(sparkline, ensure_ascii=False),
                    ts,
                ),
            )

        with _STATS_LOCK:
            _STATS["active_shipments"] = len(rows)
            _STATS["active_buyers"] = len(by_buyer)
            _STATS["last_recompute_at"] = ts
            _STATS["last_error"] = None

        return {
            "active_shipments": len(rows),
            "active_buyers": len(by_buyer),
            "signals": dict(signal_counts),
            "anchor_date": global_anchor.isoformat() if global_anchor else None,
        }
    except Exception as exc:
        with _STATS_LOCK:
            _STATS["recompute_errors"] += 1
            _STATS["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        _rate_limited_warn("customs_radar: recompute failed: %s", exc)
        raise


# ---------------------------------------------------------------------------
# Query APIs (Overview, Buyers, Buyer Detail Drawer, Suppliers, Exports)
# ---------------------------------------------------------------------------
def get_overview(conn) -> dict[str, Any]:
    ensure_tables(conn)
    ship_row = conn.execute(
        """SELECT COUNT(*) AS cnt, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d
           FROM customs_radar_shipments
           WHERE is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0"""
    ).fetchone()
    buyer_row = conn.execute(
        """SELECT COUNT(*) AS total_buyers,
                  SUM(CASE WHEN score_trial > 0 THEN 1 ELSE 0 END) AS trial_cnt,
                  SUM(CASE WHEN score_drop > 0 THEN 1 ELSE 0 END) AS drop_cnt,
                  SUM(CASE WHEN score_growth > 0 THEN 1 ELSE 0 END) AS growth_cnt,
                  SUM(CASE WHEN score_high_price > 0 THEN 1 ELSE 0 END) AS high_price_cnt,
                  SUM(CASE WHEN score_total > 0 THEN 1 ELSE 0 END) AS any_anomaly_cnt
           FROM customs_radar_buyer_rollups"""
    ).fetchone()
    countries = [
        {"country": r["buyer_country"] or "未知", "buyers": r["cnt"]}
        for r in conn.execute(
            """SELECT buyer_country, COUNT(*) AS cnt
               FROM customs_radar_buyer_rollups
               GROUP BY buyer_country ORDER BY cnt DESC LIMIT 15"""
        ).fetchall()
    ]
    batch_cnt = conn.execute(
        "SELECT COUNT(*) FROM customs_radar_batches WHERE status = 'completed'"
    ).fetchone()[0]
    blocklist = [
        dict(r)
        for r in conn.execute(
            "SELECT id, kind, pattern, source, created_by, created_at FROM customs_radar_blocklist ORDER BY source DESC, id DESC LIMIT 120"
        ).fetchall()
    ]
    return {
        "ok": True,
        "active_shipments": int(ship_row["cnt"] or 0),
        "min_trade_date": ship_row["min_d"],
        "max_trade_date": ship_row["max_d"],
        "total_buyers": int(buyer_row["total_buyers"] or 0),
        "any_anomaly_buyers": int(buyer_row["any_anomaly_cnt"] or 0),
        "signal_counts": {
            "trial_lcl": int(buyer_row["trial_cnt"] or 0),
            "supplier_drop": int(buyer_row["drop_cnt"] or 0),
            "volume_growth": int(buyer_row["growth_cnt"] or 0),
            "high_price_single": int(buyer_row["high_price_cnt"] or 0),
        },
        "batch_count": int(batch_cnt or 0),
        "countries": countries,
        "settings": get_settings(conn),
        "blocklist": blocklist,
    }


def list_batches(conn) -> list[dict[str, Any]]:
    ensure_tables(conn)
    return [
        dict(r)
        for r in conn.execute(
            """SELECT batch_id, filename, source_format, uploaded_by, uploaded_at,
                      raw_rows, inserted_rows, duplicate_rows, forwarder_rows,
                      noise_rows, excluded_country_rows, min_trade_date, max_trade_date, status
               FROM customs_radar_batches
               WHERE status <> 'deleted'
               ORDER BY uploaded_at DESC LIMIT 100"""
        ).fetchall()
    ]


def delete_batch(conn, batch_id: str) -> dict[str, Any]:
    ensure_tables(conn)
    row = conn.execute(
        "SELECT batch_id FROM customs_radar_batches WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if not row:
        return {"ok": False, "error": "batch_not_found"}
    del_cur = conn.execute("DELETE FROM customs_radar_shipments WHERE batch_id = ?", (batch_id,))
    conn.execute("UPDATE customs_radar_batches SET status = 'deleted' WHERE batch_id = ?", (batch_id,))
    recomp = recompute_rollups(conn)
    return {"ok": True, "batch_id": batch_id, "deleted_shipments": int(del_cur.rowcount or 0), "rollup_summary": recomp}


def list_buyers(
    conn,
    *,
    signal: str = "all",
    country: str = "",
    market_group: str = "",
    category: str = "",
    grade: str = "",
    size_band: str = "",
    mark: str = "active",
    q: str = "",
    sort: str = "score",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    ensure_tables(conn)
    rows = conn.execute(
        """SELECT r.*, COALESCE(m.mark_status, 'normal') AS mark_status,
                  COALESCE(m.note, '') AS mark_note
           FROM customs_radar_buyer_rollups r
           LEFT JOIN customs_radar_buyer_marks m ON m.buyer_norm = r.buyer_norm"""
    ).fetchall()

    items: list[dict[str, Any]] = []
    q_low = (q or "").strip().lower()
    cat_low = (category or "").strip().lower()
    grade_up = (grade or "").strip().upper()
    ctry_low = (country or "").strip().lower()

    for raw in rows:
        it = dict(raw)
        it["categories"] = json.loads(it.pop("categories_json") or "[]")
        it["grades"] = json.loads(it.pop("grades_json") or "[]")
        it["signal_flags"] = json.loads(it.pop("signal_flags_json") or "[]")
        it["signal_metrics"] = json.loads(it.pop("signal_metrics_json") or "{}")
        it["sparkline_12m"] = json.loads(it.pop("sparkline_12m_json") or "[]")

        # Mark filter
        ms = it["mark_status"]
        if mark == "active" and ms == "ignored":
            continue
        if mark == "starred" and ms != "starred":
            continue
        if mark == "ignored" and ms != "ignored":
            continue

        # Signal filter
        if signal == "anomaly" and float(it["score_total"]) <= 0:
            continue
        elif signal == "trial_lcl" and float(it["score_trial"]) <= 0:
            continue
        elif signal == "supplier_drop" and float(it["score_drop"]) <= 0:
            continue
        elif signal == "volume_growth" and float(it["score_growth"]) <= 0:
            continue
        elif signal == "high_price_single" and float(it["score_high_price"]) <= 0:
            continue
        elif signal == "starred" and ms != "starred":
            continue

        # Market / country filter
        if market_group == "focus_5" and it["buyer_country"] not in FOCUS_5_MARKETS:
            continue
        elif market_group == "europe_11" and it["buyer_country"] not in EUROPE_11:
            continue
        if ctry_low and it["buyer_country"].lower() != ctry_low:
            continue

        if cat_low and cat_low not in it["categories"]:
            continue
        if grade_up and not any(g.upper() == grade_up or grade_up in g.upper() for g in it["grades"]):
            continue
        if size_band and it["size_band"] != size_band:
            continue

        if q_low:
            hay = " ".join([
                it["buyer_display"], it["buyer_norm"], it["buyer_country"],
                " ".join(it["grades"]), it["mark_note"],
                json.dumps(it["signal_metrics"], ensure_ascii=False),
            ]).lower()
            if q_low not in hay:
                continue

        items.append(it)

    if sort == "tons":
        items.sort(key=lambda x: (-float(x["est_annual_tons"]), -float(x["score_total"]), x["buyer_display"]))
    elif sort == "recent":
        items.sort(key=lambda x: (x["last_date"] or "", float(x["score_total"])), reverse=True)
    elif sort == "shipments":
        items.sort(key=lambda x: (-int(x["shipment_count"]), -float(x["score_total"])))
    else:
        items.sort(key=lambda x: (-float(x["score_total"]), -float(x["est_annual_tons"]), -(x["shipment_count"] or 0)))

    total = len(items)
    page = max(1, int(page))
    page_size = max(1, min(200, int(page_size)))
    start = (page - 1) * page_size
    return {
        "ok": True,
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items[start:start + page_size],
    }


def get_buyer_detail(conn, buyer_norm: str) -> dict[str, Any]:
    ensure_tables(conn)
    rollup_row = conn.execute(
        """SELECT r.*, COALESCE(m.mark_status, 'normal') AS mark_status,
                  COALESCE(m.note, '') AS mark_note, COALESCE(m.alias_of, '') AS alias_of
           FROM customs_radar_buyer_rollups r
           LEFT JOIN customs_radar_buyer_marks m ON m.buyer_norm = r.buyer_norm
           WHERE r.buyer_norm = ?""",
        (buyer_norm,),
    ).fetchone()
    if not rollup_row:
        return {"ok": False, "error": "buyer_not_found"}

    rollup = dict(rollup_row)
    rollup["categories"] = json.loads(rollup.pop("categories_json") or "[]")
    rollup["grades"] = json.loads(rollup.pop("grades_json") or "[]")
    rollup["signal_flags"] = json.loads(rollup.pop("signal_flags_json") or "[]")
    rollup["signal_metrics"] = json.loads(rollup.pop("signal_metrics_json") or "{}")
    rollup["sparkline_12m"] = json.loads(rollup.pop("sparkline_12m_json") or "[]")

    # Include any merged aliases pointing to this buyer_norm
    alias_norms = [buyer_norm] + [
        r["buyer_norm"]
        for r in conn.execute(
            "SELECT buyer_norm FROM customs_radar_buyer_marks WHERE alias_of = ?", (buyer_norm,)
        ).fetchall()
    ]
    placeholders = ",".join("?" for _ in alias_norms)
    ships = [
        dict(r)
        for r in conn.execute(
            f"""SELECT id, batch_id, trade_date, trade_month, buyer_display, buyer_country,
                       seller_norm, seller_display, seller_country, seller_tier,
                       hs_code, product_desc, matched_category, matched_grades_json,
                       weight_kg, value_usd, unit_price_usd_kg, transport_mode,
                       qty_text, port_loading, port_unloading, bl_no
                FROM customs_radar_shipments
                WHERE buyer_norm IN ({placeholders})
                  AND is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0
                ORDER BY trade_date DESC""",
            tuple(alias_norms),
        ).fetchall()
    ]
    for s in ships:
        s["matched_grades"] = json.loads(s.pop("matched_grades_json") or "[]")

    # Peer median reference for buyer's primary country & category
    peer_median = None
    main_cat = rollup["categories"][0] if rollup["categories"] else None
    if main_cat:
        peer_rows = conn.execute(
            """SELECT unit_price_usd_kg FROM customs_radar_shipments
               WHERE buyer_country = ? AND matched_category = ?
                 AND unit_price_usd_kg IS NOT NULL
                 AND is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0""",
            (rollup["buyer_country"], main_cat),
        ).fetchall()
        vals = [float(r["unit_price_usd_kg"]) for r in peer_rows]
        if len(vals) < 3:
            peer_rows = conn.execute(
                """SELECT unit_price_usd_kg FROM customs_radar_shipments
                   WHERE matched_category = ? AND unit_price_usd_kg IS NOT NULL
                     AND is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0""",
                (main_cat,),
            ).fetchall()
            vals = [float(r["unit_price_usd_kg"]) for r in peer_rows]
        if vals:
            peer_median = round(statistics.median(vals), 3)

    # Supplier breakdown + monthly stacked series (up to 24 months)
    cfg = get_settings(conn)
    drop_silent = int(cfg.get("drop_silent_days", 90))
    trial_win = int(cfg.get("trial_window_days", 60))
    anchor_str = conn.execute(
        """SELECT MAX(trade_date) FROM customs_radar_shipments
           WHERE buyer_country = ? AND is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0""",
        (rollup["buyer_country"],),
    ).fetchone()[0] or rollup["last_date"] or date.today().isoformat()
    anchor_dt = _parse_iso(anchor_str)

    sup_agg: dict[str, dict[str, Any]] = {}
    month_sup_kg: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    price_points: list[dict[str, Any]] = []
    total_kg = sum(float(s["weight_kg"] or 0.0) for s in ships)

    for s in reversed(ships):  # chronological
        sn = s["seller_norm"]
        w = float(s["weight_kg"] or 0.0)
        entry = sup_agg.setdefault(
            sn,
            {
                "seller_norm": sn,
                "seller_display": s["seller_display"],
                "seller_country": s["seller_country"],
                "seller_tier": s["seller_tier"],
                "shipments": 0,
                "total_kg": 0.0,
                "total_usd": 0.0,
                "prices": [],
                "first_date": s["trade_date"],
                "last_date": s["trade_date"],
            },
        )
        entry["shipments"] += 1
        entry["total_kg"] += w
        entry["total_usd"] += float(s["value_usd"] or 0.0)
        entry["last_date"] = s["trade_date"]
        if s["unit_price_usd_kg"] is not None:
            entry["prices"].append(float(s["unit_price_usd_kg"]))
            price_points.append({
                "date": s["trade_date"],
                "price": round(float(s["unit_price_usd_kg"]), 3),
                "seller": s["seller_display"],
                "weight_kg": round(w, 1),
            })
        month_sup_kg[s["trade_month"]][sn] += w if w > 0 else 1.0

    suppliers_out: list[dict[str, Any]] = []
    for sn, e in sup_agg.items():
        first_d = _parse_iso(e["first_date"])
        last_d = _parse_iso(e["last_date"])
        share_pct = round((e["total_kg"] / total_kg * 100.0), 1) if total_kg > 0 else round(e["shipments"] / max(1, len(ships)) * 100.0, 1)
        silent_days = (anchor_dt - last_d).days
        if (anchor_dt - first_d).days <= trial_win and e["shipments"] <= 2:
            status = "new_trial"
        elif silent_days >= drop_silent and share_pct >= 20.0:
            status = "silent_drop"
        else:
            status = "active"
        suppliers_out.append({
            "seller_norm": sn,
            "seller_display": e["seller_display"],
            "seller_country": e["seller_country"],
            "seller_tier": e["seller_tier"],
            "shipments": e["shipments"],
            "total_kg": round(e["total_kg"], 1),
            "total_tons": round(e["total_kg"] / 1000.0, 2),
            "share_pct": share_pct,
            "avg_price": round(statistics.mean(e["prices"]), 3) if e["prices"] else None,
            "first_date": e["first_date"],
            "last_date": e["last_date"],
            "silent_days": silent_days,
            "status": status,
        })
    suppliers_out.sort(key=lambda x: (-x["total_kg"], -x["shipments"]))

    # Keep top 6 suppliers individually + group rest as "Other" for crisp stacked bar chart
    top_seller_norms = [s["seller_norm"] for s in suppliers_out[:6]]
    top_seller_labels = {s["seller_norm"]: s["seller_display"] for s in suppliers_out[:6]}
    months_24 = _month_keys_ending_at(anchor_dt, 24)
    # Trim leading empty months if history < 24m (keep at least 12m)
    non_zero_idx = next((i for i, mk in enumerate(months_24) if month_sup_kg.get(mk)), 12)
    months_axis = months_24[min(non_zero_idx, 12):]

    stacked_months: list[dict[str, Any]] = []
    for mk in months_axis:
        seg: dict[str, float] = {}
        other_sum = 0.0
        for sn, val in month_sup_kg.get(mk, {}).items():
            if sn in top_seller_norms:
                seg[sn] = round(val, 1)
            else:
                other_sum += val
        if other_sum > 0:
            seg["__OTHER__"] = round(other_sum, 1)
        stacked_months.append({"month": mk, "segments": seg, "total_kg": round(sum(seg.values()), 1)})

    legend = [{"key": sn, "label": top_seller_labels[sn]} for sn in top_seller_norms]
    if any("__OTHER__" in m["segments"] for m in stacked_months):
        legend.append({"key": "__OTHER__", "label": "其他供应商"})

    return {
        "ok": True,
        "buyer": rollup,
        "anchor_date": anchor_dt.isoformat(),
        "peer_median_price": peer_median,
        "suppliers": suppliers_out,
        "stacked_series": {"legend": legend, "months": stacked_months},
        "price_series": price_points[-80:],
        "shipments": ships[:200],
        "shipments_total": len(ships),
    }


def set_buyer_mark(
    conn,
    buyer_norm: str,
    *,
    mark_status: str | None = None,
    note: str | None = None,
    alias_of: str | None = None,
    actor: str = "alex",
) -> dict[str, Any]:
    ensure_tables(conn)
    existing = conn.execute(
        "SELECT mark_status, note, alias_of FROM customs_radar_buyer_marks WHERE buyer_norm = ?",
        (buyer_norm,),
    ).fetchone()
    st = mark_status if mark_status in ("normal", "starred", "ignored") else (existing["mark_status"] if existing else "normal")
    nt = (note[:300] if note is not None else (existing["note"] if existing else ""))
    al = (alias_of.strip() if alias_of is not None else (existing["alias_of"] if existing else ""))
    if al == buyer_norm:
        al = ""
    ts = now_str()
    conn.execute(
        """INSERT INTO customs_radar_buyer_marks (buyer_norm, mark_status, note, alias_of, updated_by, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(buyer_norm) DO UPDATE SET
               mark_status = excluded.mark_status,
               note = excluded.note,
               alias_of = excluded.alias_of,
               updated_by = excluded.updated_by,
               updated_at = excluded.updated_at""",
        (buyer_norm, st, nt, al, actor, ts),
    )
    recomp = None
    if alias_of is not None:
        recomp = recompute_rollups(conn)
    return {"ok": True, "buyer_norm": buyer_norm, "mark_status": st, "note": nt, "alias_of": al, "recomputed": recomp is not None}


def add_blocklist_entry(conn, *, kind: str, pattern: str, actor: str = "alex") -> dict[str, Any]:
    ensure_tables(conn)
    if kind not in ("forwarder_name", "noise_keyword"):
        raise ValueError("kind 仅支持 forwarder_name 或 noise_keyword")
    pat = _clean_text(pattern).lower()
    if len(pat) < 2:
        raise ValueError("黑名单关键词长度至少 2 个字符")
    ts = now_str()
    conn.execute(
        """INSERT INTO customs_radar_blocklist (kind, pattern, source, created_by, created_at)
           VALUES (?, ?, 'manual', ?, ?)
           ON CONFLICT(kind, pattern) DO NOTHING""",
        (kind, pat, actor, ts),
    )
    recomp = recompute_rollups(conn, refresh_blocklist=True)
    return {"ok": True, "kind": kind, "pattern": pat, "rollup_summary": recomp}


def delete_blocklist_entry(conn, entry_id: int) -> dict[str, Any]:
    ensure_tables(conn)
    cur = conn.execute("DELETE FROM customs_radar_blocklist WHERE id = ?", (entry_id,))
    if not cur.rowcount:
        return {"ok": False, "error": "entry_not_found"}
    recomp = recompute_rollups(conn, refresh_blocklist=True)
    return {"ok": True, "deleted_id": entry_id, "rollup_summary": recomp}


def update_settings(conn, patch: dict[str, Any], actor: str = "alex") -> dict[str, Any]:
    ensure_tables(conn)
    cur = get_settings(conn)
    bounds = {
        "trial_window_days": (14, 180, int),
        "trial_max_kg": (50.0, 25000.0, float),
        "trial_min_history_shipments": (1, 20, int),
        "drop_silent_days": (30, 365, int),
        "drop_pct_threshold": (20.0, 95.0, float),
        "core_supplier_min_share": (0.15, 0.95, float),
        "core_supplier_min_shipments": (2, 20, int),
        "growth_pct_threshold": (15.0, 300.0, float),
        "growth_min_delta_kg": (100.0, 100000.0, float),
        "single_supplier_share": (0.50, 1.0, float),
        "high_price_premium_pct": (5.0, 100.0, float),
    }
    for k, (lo, hi, caster) in bounds.items():
        if k in patch and patch[k] is not None:
            v = caster(patch[k])
            cur[k] = max(lo, min(hi, v))
    ts = now_str()
    conn.execute(
        """INSERT INTO customs_radar_settings (id, config_json, updated_by, updated_at)
           VALUES (1, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               config_json = excluded.config_json,
               updated_by = excluded.updated_by,
               updated_at = excluded.updated_at""",
        (json.dumps(cur, ensure_ascii=False), actor, ts),
    )
    recomp = recompute_rollups(conn)
    return {"ok": True, "settings": cur, "rollup_summary": recomp}


# ---------------------------------------------------------------------------
# Supplier Reverse Lookup ("大厂/竞品反查")
# ---------------------------------------------------------------------------
def search_suppliers(
    conn,
    *,
    q: str = "",
    tier: str = "",
    buyer_country: str = "",
    limit: int = 60,
) -> dict[str, Any]:
    ensure_tables(conn)
    rows = conn.execute(
        """SELECT seller_norm, MAX(seller_display) AS seller_display,
                  MAX(seller_country) AS seller_country, MAX(seller_tier) AS seller_tier,
                  COUNT(*) AS shipments, COUNT(DISTINCT buyer_norm) AS buyer_count,
                  SUM(COALESCE(weight_kg, 0)) AS total_kg,
                  MIN(trade_date) AS first_date, MAX(trade_date) AS last_date
           FROM customs_radar_shipments
           WHERE is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0
             AND seller_norm <> 'UNKNOWN SUPPLIER'
           GROUP BY seller_norm
           ORDER BY total_kg DESC, shipments DESC"""
    ).fetchall()

    q_low = (q or "").strip().lower()
    tier_low = (tier or "").strip().lower()
    ctry_low = (buyer_country or "").strip().lower()

    # Optional country filter via secondary lookup
    allowed_sellers: set[str] | None = None
    if ctry_low:
        allowed_sellers = {
            r["seller_norm"]
            for r in conn.execute(
                """SELECT DISTINCT seller_norm FROM customs_radar_shipments
                   WHERE LOWER(buyer_country) = ? AND is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0""",
                (ctry_low,),
            ).fetchall()
        }

    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        if tier_low and d["seller_tier"] != tier_low:
            continue
        if allowed_sellers is not None and d["seller_norm"] not in allowed_sellers:
            continue
        if q_low and q_low not in f"{d['seller_display']} {d['seller_norm']} {d['seller_country']}".lower():
            continue
        d["total_tons"] = round(float(d["total_kg"] or 0.0) / 1000.0, 2)
        out.append(d)
        if len(out) >= limit:
            break
    return {"ok": True, "total": len(out), "items": out}


def get_supplier_buyers(conn, seller_query: str) -> dict[str, Any]:
    """Reverse lookup all overseas buyers of a matched supplier (exact norm or substring)."""
    ensure_tables(conn)
    sq = _clean_text(seller_query).upper()
    if not sq:
        return {"ok": False, "error": "empty_supplier_query"}

    # Match exact seller_norm first; otherwise substring match (e.g. "BASF" matches BASF SE, BASF KOREA, etc.)
    ships = [
        dict(r)
        for r in conn.execute(
            """SELECT buyer_norm, buyer_display, buyer_country,
                      seller_norm, seller_display, trade_date,
                      weight_kg, value_usd, unit_price_usd_kg, matched_grades_json
               FROM customs_radar_shipments
               WHERE is_forwarder = 0 AND is_noise = 0 AND is_excluded_country = 0
                 AND (seller_norm = ? OR seller_norm LIKE ? OR UPPER(seller_display) LIKE ?)
               ORDER BY trade_date DESC""",
            (sq, f"%{sq}%", f"%{sq}%"),
        ).fetchall()
    ]
    if not ships:
        return {"ok": True, "query": seller_query, "matched_sellers": [], "buyers": []}

    matched_sellers = sorted({s["seller_display"] for s in ships})
    rollup_map = {
        r["buyer_norm"]: dict(r)
        for r in conn.execute(
            """SELECT buyer_norm, buyer_display, buyer_country, total_weight_kg, est_annual_tons,
                      size_band, score_total, primary_signal, shipment_count
               FROM customs_radar_buyer_rollups"""
        ).fetchall()
    }

    by_buyer: dict[str, dict[str, Any]] = {}
    for s in ships:
        bn = s["buyer_norm"]
        roll = rollup_map.get(bn)
        ent = by_buyer.setdefault(
            bn,
            {
                "buyer_norm": bn,
                "buyer_display": roll["buyer_display"] if roll else s["buyer_display"],
                "buyer_country": roll["buyer_country"] if roll else s["buyer_country"],
                "supplier_shipments": 0,
                "supplier_kg": 0.0,
                "supplier_usd": 0.0,
                "prices": [],
                "grades": set(),
                "last_date": s["trade_date"],
                "first_date": s["trade_date"],
                "buyer_total_kg": float(roll["total_weight_kg"] or 0.0) if roll else 0.0,
                "est_annual_tons": float(roll["est_annual_tons"] or 0.0) if roll else 0.0,
                "size_band": roll["size_band"] if roll else "micro",
                "score_total": float(roll["score_total"] or 0.0) if roll else 0.0,
                "primary_signal": roll["primary_signal"] if roll else "normal",
            },
        )
        ent["supplier_shipments"] += 1
        ent["supplier_kg"] += float(s["weight_kg"] or 0.0)
        ent["supplier_usd"] += float(s["value_usd"] or 0.0)
        if s["trade_date"] < ent["first_date"]:
            ent["first_date"] = s["trade_date"]
        if s["trade_date"] > ent["last_date"]:
            ent["last_date"] = s["trade_date"]
        if s["unit_price_usd_kg"] is not None:
            ent["prices"].append(float(s["unit_price_usd_kg"]))
        try:
            for g in json.loads(s["matched_grades_json"] or "[]"):
                ent["grades"].add(g)
        except Exception:
            pass

    buyers_out: list[dict[str, Any]] = []
    for ent in by_buyer.values():
        dep = (ent["supplier_kg"] / ent["buyer_total_kg"] * 100.0) if ent["buyer_total_kg"] > 0 else 100.0
        buyers_out.append({
            "buyer_norm": ent["buyer_norm"],
            "buyer_display": ent["buyer_display"],
            "buyer_country": ent["buyer_country"],
            "supplier_shipments": ent["supplier_shipments"],
            "supplier_tons": round(ent["supplier_kg"] / 1000.0, 2),
            "dependency_pct": round(min(100.0, dep), 1),
            "single_source_vulnerable": dep >= 80.0,
            "avg_price": round(statistics.mean(ent["prices"]), 3) if ent["prices"] else None,
            "grades": sorted(ent["grades"])[:8],
            "first_date": ent["first_date"],
            "last_date": ent["last_date"],
            "est_annual_tons": ent["est_annual_tons"],
            "size_band": ent["size_band"],
            "score_total": ent["score_total"],
            "primary_signal": ent["primary_signal"],
        })
    buyers_out.sort(key=lambda x: (-int(x["single_source_vulnerable"]), -x["dependency_pct"], -x["supplier_tons"]))

    return {
        "ok": True,
        "query": seller_query,
        "matched_sellers": matched_sellers[:20],
        "total_buyers": len(buyers_out),
        "vulnerable_buyers": sum(1 for b in buyers_out if b["single_source_vulnerable"]),
        "buyers": buyers_out,
    }


# ---------------------------------------------------------------------------
# Export Helpers (Multi-Sheet Excel + Standalone Offline HTML Report)
# ---------------------------------------------------------------------------
SIGNAL_LABELS_ZH: dict[str, str] = {
    "trial_lcl": "拼箱/空运试样",
    "supplier_drop": "老供应商掉量/断供",
    "volume_growth": "采购显著放量",
    "high_price_single": "高价单一依赖",
    "normal": "常规采购",
}


def format_signal_summary_zh(metrics: dict[str, Any]) -> str:
    parts: list[str] = []
    if "trial" in metrics:
        t = metrics["trial"]
        mode = "空运" if t.get("air") else "小批"
        parts.append(f"近{t.get('days_ago')}天向新供 {t.get('seller')} {mode}试单 {t.get('weight_kg')}kg")
    if "drop" in metrics:
        d = metrics["drop"]
        if float(d.get("drop_pct") or 0) >= 99.9:
            parts.append(f"原主供 {d.get('seller')}(占{d.get('share_pct')}%) 已沉默{d.get('silent_days')}天")
        else:
            parts.append(f"原主供 {d.get('seller')} 出货骤降{d.get('drop_pct')}%")
    if "growth" in metrics:
        g = metrics["growth"]
        parts.append(f"近半年放量+{g.get('growth_pct')}%(+{g.get('delta_tons')}吨)")
    if "high_price" in metrics:
        h = metrics["high_price"]
        prem = f"均价高于同国中位+{h.get('premium_pct')}%" if h.get("premium_pct") is not None else "高价原厂单一依赖"
        parts.append(f"{h.get('seller')}占比{h.get('share_pct')}% · {prem}")
    return "；".join(parts) if parts else "常规稳定采购"


def export_xlsx_bytes(conn, **filters: Any) -> bytes:
    data = list_buyers(conn, page=1, page_size=5000, **filters)
    items = data["items"]
    wb = Workbook()
    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)

    def write_sheet(ws, title: str, rows_subset: list[dict[str, Any]]) -> None:
        ws.title = title
        headers = [
            "异动总分", "主信号", "买家名称", "目的国", "匹配牌号",
            "年估算吨位(t)", "体量档", "总票数", "供应商数",
            "试样分", "掉量分", "放量分", "高价分",
            "末次提单日", "人工标记", "异动诊断摘要", "备注",
        ]
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=col_idx)
            c.fill = header_fill
            c.font = header_font
            c.alignment = Alignment(horizontal="center", vertical="center")
        for it in rows_subset:
            ws.append([
                it["score_total"],
                SIGNAL_LABELS_ZH.get(it["primary_signal"], it["primary_signal"]),
                it["buyer_display"],
                it["buyer_country"],
                ", ".join(it["grades"]),
                it["est_annual_tons"],
                it["size_band"],
                it["shipment_count"],
                it["supplier_count"],
                it["score_trial"],
                it["score_drop"],
                it["score_growth"],
                it["score_high_price"],
                it["last_date"],
                it["mark_status"],
                format_signal_summary_zh(it["signal_metrics"]),
                it["mark_note"],
            ])
        widths = [10, 18, 34, 15, 22, 14, 12, 9, 10, 8, 8, 8, 8, 13, 10, 48, 24]
        for idx, w in enumerate(widths, 1):
            col_letter = ws.cell(row=1, column=idx).column_letter
            ws.column_dimensions[col_letter].width = w

    write_sheet(wb.active, "异动总榜", items)
    write_sheet(wb.create_sheet(), "拼箱空运试样", [x for x in items if float(x["score_trial"]) > 0])
    write_sheet(wb.create_sheet(), "老供掉量断供", [x for x in items if float(x["score_drop"]) > 0])
    write_sheet(wb.create_sheet(), "采购放量与高价", [x for x in items if float(x["score_growth"]) > 0 or float(x["score_high_price"]) > 0])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_html_report(conn, **filters: Any) -> str:
    ov = get_overview(conn)
    data = list_buyers(conn, page=1, page_size=500, **filters)
    items = data["items"]
    rows_html = []
    for it in items:
        prim = str(it.get("primary_signal") or "normal")
        sig_label = str(SIGNAL_LABELS_ZH.get(prim, prim))
        summary = format_signal_summary_zh(it["signal_metrics"])
        grades_html = " ".join(f"<span class='tag'>{html_lib.escape(str(g))}</span>" for g in it["grades"][:5])
        rows_html.append(
            f"<tr>"
            f"<td><b>{it['score_total']}</b></td>"
            f"<td><span class='pill p-{html_lib.escape(prim)}'>{html_lib.escape(sig_label)}</span></td>"
            f"<td><b>{html_lib.escape(str(it.get('buyer_display') or ''))}</b><div class='sub'>{html_lib.escape(str(it.get('buyer_country') or ''))}</div></td>"
            f"<td>{grades_html or '—'}</td>"
            f"<td>{it['est_annual_tons']} t/yr<div class='sub'>{it['shipment_count']} 票 / {it['supplier_count']} 供</div></td>"
            f"<td>{html_lib.escape(summary)}</td>"
            f"<td>{html_lib.escape(str(it.get('last_date') or '—'))}</td>"
            f"</tr>"
        )
    table_body = "\n".join(rows_html) or "<tr><td colspan='7' style='text-align:center;padding:24px;color:#64748b'>暂无符合条件的数据</td></tr>"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>澜晶海关提单异动战报</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px;}}
.wrap{{max-width:1280px;margin:0 auto;}}
h1{{margin:0 0 6px;font-size:22px;}} .meta{{color:#94a3b8;font-size:13px;margin-bottom:18px;}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:18px;}}
.kpi{{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px;}}
.kpi .v{{font-size:22px;font-weight:700;}} .kpi .k{{font-size:12px;color:#94a3b8;margin-top:4px;}}
table{{width:100%;border-collapse:collapse;background:#1e293b;border-radius:10px;overflow:hidden;font-size:13px;}}
th,td{{padding:10px 12px;border-bottom:1px solid #334155;text-align:left;vertical-align:top;}}
th{{background:#0b1220;color:#94a3b8;font-weight:600;}}
.sub{{font-size:11px;color:#94a3b8;margin-top:2px;}}
.tag{{display:inline-block;padding:1px 6px;border-radius:4px;background:#334155;color:#cbd5e1;font-size:11px;margin:1px 2px;}}
.pill{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;}}
.p-trial_lcl{{background:#7f1d1d;color:#fecaca;}} .p-supplier_drop{{background:#78350f;color:#fde68a;}}
.p-volume_growth{{background:#14532d;color:#bbf7d0;}} .p-high_price_single{{background:#1e3a8a;color:#bfdbfe;}}
.p-normal{{background:#334155;color:#cbd5e1;}}
</style></head><body><div class="wrap">
<h1>澜晶化学 · 海关提单供应商更换异动战报</h1>
<div class="meta">生成时间：{html_lib.escape(now_str())} · 数据截止日：{html_lib.escape(ov.get('max_trade_date') or '—')} · 展示 {len(items)} 家买家</div>
<div class="kpis">
  <div class="kpi"><div class="v">{ov['active_shipments']}</div><div class="k">有效基线提单</div></div>
  <div class="kpi"><div class="v">{ov['total_buyers']}</div><div class="k">分析买家总数</div></div>
  <div class="kpi"><div class="v" style="color:#f87171">{ov['signal_counts']['trial_lcl']}</div><div class="k">🔥 拼箱/空运试样</div></div>
  <div class="kpi"><div class="v" style="color:#fbbf24">{ov['signal_counts']['supplier_drop']}</div><div class="k">⚠️ 老供掉量/断供</div></div>
  <div class="kpi"><div class="v" style="color:#4ade80">{ov['signal_counts']['volume_growth']}</div><div class="k">📈 采购显著放量</div></div>
</div>
<table><thead><tr><th>总分</th><th>主信号</th><th>买家 / 国家</th><th>匹配牌号</th><th>体量估算</th><th>异动诊断</th><th>末次提单</th></tr></thead>
<tbody>{table_body}</tbody></table></div></body></html>"""
