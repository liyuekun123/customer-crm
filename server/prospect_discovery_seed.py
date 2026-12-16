"""Idempotent seed data for the Prospect Discovery MVP.

Only inserts missing products. Existing rows are never overwritten so later manual
configuration remains authoritative.
"""
from __future__ import annotations

import json
import re


# Discovery no longer owns a separate tiny product universe.  The CRM `products`
# table (catalog + user-confirmed exceptions) is authoritative.  Existing hand-
# tuned MVP profiles stay untouched; catalog products missing from discovery get
# a conservative generated profile so every sellable Luoke grade is selectable.
CATEGORY_DEFAULTS = {
    "抗氧剂": ("Antioxidant", "antioxidant", ["polymer antioxidant", "plastic antioxidant"], ["masterbatch", "polymer compounding", "polyolefin"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder"]),
    "ANTIOXIDANTS": ("Antioxidant", "antioxidant", ["polymer antioxidant", "plastic antioxidant"], ["masterbatch", "polymer compounding", "polyolefin"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder"]),
    "复配": ("Antioxidant", "antioxidant blend", ["antioxidant blend", "polymer stabilizer package"], ["masterbatch", "polymer compounding", "polyolefin"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder"]),
    "紫外线吸收剂": ("UV Absorber", "UV absorber", ["polymer UV absorber", "UV stabilizer"], ["masterbatch", "plastic compounding", "coatings"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder", "coating manufacturer"]),
    "受阻胺光稳定剂": ("HALS", "HALS light stabilizer", ["hindered amine light stabilizer", "polymer light stabilizer"], ["masterbatch", "film", "outdoor plastics", "polyolefin"], ["polymer additives distributor", "masterbatch manufacturer", "film manufacturer", "plastic compounder"]),
    "阻燃剂": ("Flame Retardant", "flame retardant", ["polymer flame retardant", "flame retardant additive"], ["engineering plastics", "wire and cable", "polymer compounding", "masterbatch"], ["flame retardant distributor", "engineering plastics compounder", "cable compound manufacturer", "masterbatch manufacturer"]),
    "荧光增白剂": ("Optical Brightener", "optical brightener", ["plastic optical brightener", "fluorescent whitening agent"], ["plastics", "masterbatch", "polymer compounding"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder"]),
    "成核剂": ("Nucleating Agent", "nucleating agent", ["polymer nucleating agent", "plastic nucleating agent"], ["polypropylene", "masterbatch", "polymer compounding"], ["polymer additives distributor", "masterbatch manufacturer", "plastic compounder"]),
    "热稳定剂": ("Heat Stabilizer", "heat stabilizer", ["copper halide heat stabilizer", "polyamide heat stabilizer", "nylon heat stabilizer"], ["PA6", "PA66", "polyamide compounding", "engineering plastics compounding"], ["polyamide compounder", "engineering plastics compounder", "polymer additives distributor"]),
    "HEAT STABILIZERS": ("Heat Stabilizer", "heat stabilizer", ["copper halide heat stabilizer", "polyamide heat stabilizer", "nylon heat stabilizer"], ["PA6", "PA66", "polyamide compounding", "engineering plastics compounding"], ["polyamide compounder", "engineering plastics compounder", "polymer additives distributor"]),
    "阻聚剂": ("Polymerization Inhibitor", "polymerization inhibitor", ["polymerization inhibitor", "radical inhibitor"], ["chemical processing", "monomer storage", "polymer production"], ["chemical manufacturer", "chemical additives distributor", "polymer manufacturer"]),
    "橡胶防老剂": ("Rubber Antidegradant", "rubber antidegradant", ["rubber antioxidant", "rubber ageing protection additive", "rubber antidegradant"], ["tire rubber", "retread compounds", "natural rubber", "synthetic rubber"], ["tire retreading compound manufacturer", "tire manufacturer", "rubber compound manufacturer", "rubber additives distributor"]),
    "橡胶促进剂": ("Rubber Accelerator", "rubber vulcanization accelerator", ["rubber vulcanization accelerator", "rubber accelerator"], ["natural rubber", "synthetic rubber", "rubber latex", "vulcanization"], ["rubber compound manufacturer", "rubber latex manufacturer", "rubber additives distributor"]),
    "橡胶助剂": ("Rubber Additive", "rubber processing additive", ["rubber processing additive", "rubber compounding aid"], ["natural rubber", "chloroprene rubber", "nitrile rubber", "styrene-butadiene rubber", "butyl rubber"], ["rubber compound manufacturer", "rubber processing manufacturer", "rubber additives distributor"]),
}


def _unique(values):
    out=[]; seen=set()
    for raw in values:
        value=" ".join(str(raw or "").split()).strip()
        key=value.lower()
        if value and key not in seen:
            seen.add(key); out.append(value)
    return out


SPECIALTY_PRODUCT_PROFILES = {
    "CuI": {
        "product_code": "CuI",
        "category": "Heat Stabilizer",
        "exact": [
            "copper(I) iodide",
            "cuprous iodide",
            "7681-65-4",
            "CuI heat stabilizer",
            "copper halide stabilizer",
        ],
        "generic": [
            "copper halide heat stabilizer",
            "polyamide heat stabilizer",
            "nylon heat stabilizer",
            "thermal stabilizer polyamide",
            "heat stabilized polyamide",
        ],
        "applications": [
            "PA6",
            "PA66",
            "polyamide compounding",
            "nylon compounding",
            "glass fiber reinforced polyamide",
            "engineering plastics compounding",
            "automotive under-the-hood",
            "radiator end tank",
            "electrical connectors",
        ],
        "buyer_types": [
            "polyamide compounder",
            "nylon compound manufacturer",
            "engineering plastics compounder",
            "thermoplastic compounder",
            "polymer additives distributor",
        ],
        "negative": [
            "laboratory reagent",
            "analytical reagent",
            "research chemical",
            "sigma-aldrich",
            "university",
            "academic",
            "perovskite",
            "hole transport",
            "photovoltaic research",
        ],
    },
    "KBr": {
        "product_code": "KBr",
        "category": "Heat Stabilizer",
        "exact": [
            "potassium bromide heat stabilizer",
            "potassium bromide polyamide",
            "7758-02-3",
            "KBr heat stabilizer",
            "copper halide co-stabilizer",
        ],
        "generic": [
            "copper halide heat stabilizer",
            "polyamide heat stabilizer",
            "nylon heat stabilizer",
            "thermal stabilizer polyamide",
            "heat stabilized polyamide",
        ],
        "applications": [
            "PA6",
            "PA66",
            "polyamide compounding",
            "nylon compounding",
            "glass fiber reinforced polyamide",
            "engineering plastics compounding",
            "automotive under-the-hood",
            "radiator end tank",
            "electrical connectors",
        ],
        "buyer_types": [
            "polyamide compounder",
            "nylon compound manufacturer",
            "engineering plastics compounder",
            "thermoplastic compounder",
            "polymer additives distributor",
        ],
        "negative": [
            "laboratory reagent",
            "analytical reagent",
            "research chemical",
            "sigma-aldrich",
            "university",
            "academic",
            "ftir",
            "infrared spectroscopy",
            "kbr pellet",
            "optical window",
            "veterinary",
            "epilepsy",
            "seizure",
            "pharmaceutical",
            "darkroom",
            "photographic",
            "kellogg brown",
        ],
    },
}


def _catalog_profile(row: dict) -> dict:
    code=str(row.get("code") or "").strip()
    special = SPECIALTY_PRODUCT_PROFILES.get(code)
    if special:
        return {
            "product_code": special["product_code"],
            "category": special["category"],
            "exact": _unique(special["exact"]),
            "generic": _unique(special["generic"]),
            "applications": _unique(special["applications"]),
            "buyer_types": _unique(special["buyer_types"]),
            "negative": _unique(special["negative"]),
        }
    category, descriptor, generic, applications, buyers = CATEGORY_DEFAULTS.get(
        str(row.get("category") or "").strip(),
        ("Other", "polymer additive", ["polymer additive"], ["plastics", "polymer compounding"], ["polymer additives distributor", "plastic compounder"]),
    )
    aliases=[x.strip() for x in re.split(r"[,;]", str(row.get("aliases") or "")) if x.strip()]
    exact=[f"{code} {descriptor}", code]
    for alias in aliases:
        exact.extend((f"{alias} {descriptor}", alias))
    # RD / CuI / KBr on their own are highly ambiguous (e.g. "R&D", KBR engineering, FTIR KBr pellets).
    # Keep them available via full chemical/heat-stabilizer phrases rather than bare short tokens.
    if code.upper() in {"RD", "CUI", "KBR"}:
        exact = [x for x in exact if x.upper() != code.upper()]
    return {
        "product_code": code,
        "category": category,
        "exact": _unique(exact),
        "generic": _unique(generic),
        "applications": _unique(applications),
        "buyer_types": _unique(buyers),
        "negative": [],
    }


def sync_catalog_products(conn, now: str) -> int:
    """Add missing discovery profiles from the authoritative CRM product library.

    INSERT OR IGNORE intentionally preserves manually tuned/disabled discovery
    profiles.  Future catalog additions therefore become selectable without
    maintaining a second hard-coded list.
    """
    inserted=0
    for row in conn.execute("SELECT code,name,cas,category,applications,aliases,source FROM products ORDER BY code"):
        raw=dict(row)
        p=_catalog_profile(raw)
        if not p["product_code"]:
            continue
        aliases=[x.strip() for x in re.split(r"[,;]", str(raw.get("aliases") or "")) if x.strip()]
        # If the product library says a catalog code is the same commercial grade
        # as an already-established discovery alias (BP-12 / UV-531), keep the
        # historical discovery code rather than creating a duplicate selector.
        alias_row=None
        if aliases:
            placeholders=",".join("?" for _ in aliases)
            alias_row=conn.execute(
                f"SELECT product_code,exact_keywords_json FROM discovery_products WHERE product_code IN ({placeholders}) ORDER BY product_code LIMIT 1",
                aliases,
            ).fetchone()
        if alias_row:
            try:
                existing=json.loads(alias_row["exact_keywords_json"] or "[]")
            except (TypeError,json.JSONDecodeError):
                existing=[]
            merged=_unique(list(existing)+p["exact"])
            if merged != existing:
                conn.execute(
                    "UPDATE discovery_products SET exact_keywords_json=?,updated_at=? WHERE product_code=?",
                    (json.dumps(merged,ensure_ascii=False),now,alias_row["product_code"]),
                )
            continue
        from database_access import sql_for
        cur=conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO discovery_products
                   (product_code,category,exact_keywords_json,generic_keywords_json,
                    application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
                    is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,1,?,?)""",
                pg="""INSERT INTO discovery_products
                   (product_code,category,exact_keywords_json,generic_keywords_json,
                    application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
                    is_active,created_at,updated_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,1,%s,%s)
                   ON CONFLICT (product_code) DO NOTHING""",
            ),
            (p["product_code"],p["category"],json.dumps(p["exact"],ensure_ascii=False),
             json.dumps(p["generic"],ensure_ascii=False),json.dumps(p["applications"],ensure_ascii=False),
             json.dumps(p["buyer_types"],ensure_ascii=False),json.dumps(p["negative"],ensure_ascii=False),now,now),
        )
        inserted += max(cur.rowcount,0)
    return inserted


MVP_PRODUCTS = (
    # Antioxidants
    {"product_code":"AO-1010","category":"Antioxidant","exact":["antioxidant 1010","AO-1010"],"generic":["hindered phenolic antioxidant","polymer antioxidant"],"applications":["polypropylene","polyethylene","masterbatch","polymer compounding"],"buyer_types":["polymer additives distributor","masterbatch manufacturer","plastic compounder"],"negative":["food antioxidant","pharmaceutical antioxidant","cosmetic antioxidant"]},
    {"product_code":"AO-1076","category":"Antioxidant","exact":["antioxidant 1076","AO-1076"],"generic":["hindered phenolic antioxidant","polymer antioxidant"],"applications":["polyethylene","polypropylene","ABS","adhesives","masterbatch"],"buyer_types":["polymer additives distributor","plastic compounder","masterbatch manufacturer"],"negative":["food antioxidant","pharmaceutical antioxidant"]},
    {"product_code":"AO-168","category":"Antioxidant","exact":["antioxidant 168","AO-168"],"generic":["phosphite antioxidant","secondary antioxidant","polymer stabilizer"],"applications":["polypropylene","polyethylene","masterbatch","polymer compounding"],"buyer_types":["compound manufacturer","polymer additives distributor","masterbatch manufacturer"],"negative":[]},
    {"product_code":"AO-1330","category":"Antioxidant","exact":["antioxidant 1330","AO-1330"],"generic":["hindered phenolic antioxidant","high molecular weight antioxidant","polymer antioxidant"],"applications":["polyolefin","engineering plastics","wire and cable","polymer compounding"],"buyer_types":["polymer additives distributor","engineering plastics compounder","cable compound manufacturer"],"negative":[]},
    {"product_code":"AO-626","category":"Antioxidant","exact":["antioxidant 626","AO-626"],"generic":["phosphite antioxidant","secondary antioxidant","polymer stabilizer"],"applications":["polypropylene","polyethylene","engineering plastics","masterbatch"],"buyer_types":["polymer additives distributor","plastic compounder","masterbatch manufacturer"],"negative":[]},

    # UV Absorbers
    {"product_code":"UV-531","category":"UV Absorber","exact":["UV absorber 531","UV-531"],"generic":["benzophenone UV absorber","polymer UV absorber","UV stabilizer"],"applications":["polyolefin","PVC","coatings","adhesives","masterbatch"],"buyer_types":["polymer additives distributor","coating manufacturer","masterbatch manufacturer","plastic compounder"],"negative":["sunscreen","cosmetic UV absorber"]},
    {"product_code":"UV-328","category":"UV Absorber","exact":["UV absorber 328","UV-328"],"generic":["benzotriazole UV absorber","polymer UV absorber","UV stabilizer"],"applications":["engineering plastics","coatings","adhesives","polyolefin"],"buyer_types":["polymer additives distributor","coating manufacturer","engineering plastics compounder"],"negative":["cosmetic UV absorber"]},
    {"product_code":"UV-329","category":"UV Absorber","exact":["UV absorber 329","UV-329"],"generic":["benzotriazole UV absorber","polymer UV absorber","UV stabilizer"],"applications":["polyolefin","engineering plastics","coatings","adhesives"],"buyer_types":["polymer additives distributor","coating manufacturer","plastic compounder"],"negative":["cosmetic UV absorber"]},
    {"product_code":"UV-P","category":"UV Absorber","exact":["UV absorber P","UV-P"],"generic":["benzotriazole UV absorber","polymer UV absorber","UV stabilizer"],"applications":["PVC","polyester","coatings","adhesives","plastics"],"buyer_types":["polymer additives distributor","coating manufacturer","plastic compounder"],"negative":["cosmetic UV absorber"]},
    {"product_code":"UV-234","category":"UV Absorber","exact":["UV absorber 234","UV-234"],"generic":["benzotriazole UV absorber","high performance UV absorber","polymer UV stabilizer"],"applications":["engineering plastics","polycarbonate","polyester","coatings"],"buyer_types":["polymer additives distributor","engineering plastics compounder","coating manufacturer"],"negative":[]},

    # HALS
    {"product_code":"HALS-770","category":"HALS","exact":["HALS 770","light stabilizer 770"],"generic":["hindered amine light stabilizer","polymer light stabilizer"],"applications":["polypropylene","polyethylene","outdoor plastics","masterbatch"],"buyer_types":["polymer additives distributor","masterbatch manufacturer","plastic compounder"],"negative":[]},
    {"product_code":"HALS-944","category":"HALS","exact":["HALS 944","light stabilizer 944"],"generic":["hindered amine light stabilizer","polymer light stabilizer","UV stabilization"],"applications":["outdoor plastics","polyolefin","masterbatch","film"],"buyer_types":["polymer additives distributor","masterbatch manufacturer","film manufacturer"],"negative":[]},
    {"product_code":"HALS-622","category":"HALS","exact":["HALS 622","light stabilizer 622"],"generic":["polymeric hindered amine light stabilizer","polymer light stabilizer"],"applications":["polyolefin","film","fiber","masterbatch"],"buyer_types":["polymer additives distributor","masterbatch manufacturer","film manufacturer","fiber manufacturer"],"negative":[]},
    {"product_code":"HALS-123","category":"HALS","exact":["HALS 123","light stabilizer 123"],"generic":["hindered amine light stabilizer","low basicity light stabilizer"],"applications":["coatings","adhesives","sealants","automotive coatings"],"buyer_types":["polymer additives distributor","coating manufacturer","adhesive manufacturer"],"negative":[]},

    # Flame Retardants
    {"product_code":"DBDPE","category":"Flame Retardant","exact":["DBDPE","decabromodiphenyl ethane"],"generic":["brominated flame retardant","flame retardant additive"],"applications":["engineering plastics","wire and cable","HIPS","ABS","polyolefin"],"buyer_types":["flame retardant distributor","flame retardant supplier","engineering plastics compounder","cable compound manufacturer"],"negative":[]},
    {"product_code":"BDP","category":"Flame Retardant","exact":["BDP flame retardant","bisphenol A bis diphenyl phosphate","bisphenol A bis(diphenyl phosphate)"],"generic":["phosphate ester flame retardant","halogen free flame retardant"],"applications":["PC ABS","PPO","engineering plastics","polymer compounding"],"buyer_types":["flame retardant distributor","engineering plastics compounder","PC ABS compound manufacturer"],"negative":[]},
    {"product_code":"ADP","category":"Flame Retardant","exact":["ADP flame retardant","aluminum diethylphosphinate"],"generic":["phosphinate flame retardant","halogen free flame retardant"],"applications":["polyamide","PBT","engineering plastics","electrical compounds"],"buyer_types":["flame retardant distributor","engineering plastics compounder","polyamide compound manufacturer"],"negative":[]},
    {"product_code":"BDDP","category":"Flame Retardant","exact":["BDDP flame retardant","BDDP"],"generic":["brominated flame retardant","polymer flame retardant"],"applications":["engineering plastics","electrical plastics","polymer compounding"],"buyer_types":["flame retardant distributor","engineering plastics compounder"],"negative":[]},
    {"product_code":"FR-245","category":"Flame Retardant","exact":["FR-245 flame retardant","FR-245"],"generic":["brominated flame retardant","triazine flame retardant"],"applications":["ABS","HIPS","engineering plastics","electrical plastics"],"buyer_types":["flame retardant distributor","engineering plastics compounder","ABS compound manufacturer"],"negative":[]},
    {"product_code":"BPS","category":"Flame Retardant","exact":["BPS flame retardant","BPS polymer flame retardant"],"generic":["brominated flame retardant","polymer flame retardant"],"applications":["engineering plastics","electrical plastics","polymer compounding"],"buyer_types":["flame retardant distributor","engineering plastics compounder"],"negative":["bisphenol S research","BPS receipt","basis points"]},
)


def seed_mvp_products(conn, now: str) -> int:
    """Insert missing MVP product profiles and return the inserted row count."""
    from database_access import sql_for
    inserted = 0
    for p in MVP_PRODUCTS:
        cur = conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO discovery_products
                   (product_code,category,exact_keywords_json,generic_keywords_json,
                    application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
                    is_active,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,1,?,?)""",
                pg="""INSERT INTO discovery_products
                   (product_code,category,exact_keywords_json,generic_keywords_json,
                    application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
                    is_active,created_at,updated_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,1,%s,%s)
                   ON CONFLICT (product_code) DO NOTHING""",
            ),
            (
                p["product_code"],
                p["category"],
                json.dumps(p["exact"], ensure_ascii=False),
                json.dumps(p["generic"], ensure_ascii=False),
                json.dumps(p["applications"], ensure_ascii=False),
                json.dumps(p["buyer_types"], ensure_ascii=False),
                json.dumps(p["negative"], ensure_ascii=False),
                now,
                now,
            ),
        )
        inserted += max(cur.rowcount, 0)
    return inserted
