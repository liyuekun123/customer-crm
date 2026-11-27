#!/usr/bin/env python3
"""Add the ten missing 2026 Lanjing catalogue products and discovery profiles.

Source: official Lanjing Chemical Catalogue 2026, PR04D21, original technical
table strips verified against _QA/luoke_data_parity_20261022/all_rows.json.
User approved adding all ten (including KCB and FP-127) on 2026-10-29.
Does not touch leads, contacts, correspondence, outbound queues or run history.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import prospect_discovery_seed as DISCOVERY  # noqa: E402

PRODUCTION_DB = ROOT / "server/data/lanjing_crm.db"
PRODUCTS = (
    # code, CAS, CRM category, catalogue application column, alias, catalogue page
    ("HALS-3529", "193098-40-7", "受阻胺光稳定剂",
     "PE agricultural film; PP agricultural film; artificial turf; injection molding", "", 4),
    ("UV-571", "125304-04-3", "紫外线吸收剂",
     "PUR; PVC; PVB; PMMA; PA; PET; PP", "", 6),
    ("FR-1025", "59447-57-3", "阻燃剂",
     "PP; PE; PS; HIPS; PA; PBT; TPE; coatings; adhesives; textiles", "", 9),
    ("BR-SBS", "1195978-93-8", "阻燃剂", "PS foam", "", 10),
    ("KCB", "5089-22-5", "荧光增白剂", "PE; PP; PVC; PS; ABS", "", 11),
    ("FP-127", "40470-68-6", "荧光增白剂",
     "Polymers; coatings; inks; synthetic fibers", "", 11),
    ("PCTP", "133-49-3", "橡胶助剂",
     "Natural rubber; chloroprene rubber; nitrile rubber; styrene-butadiene rubber; butyl rubber", "", 11),
    ("ZMBT", "155-04-4", "橡胶促进剂",
     "Natural rubber; general synthetic rubber; latex", "", 11),
    ("6PPD", "793-24-8", "橡胶防老剂", "Synthetic rubber; natural rubber", "", 11),
    ("RD", "26780-96-1", "橡胶防老剂",
     "Tires; rubber shoes; rubber hoses; rubber bands; wires and cables", "TMQ", 11),
)


def expected_product(item):
    code, cas, category, apps, aliases, page = item
    return {
        "code": code, "name": code, "cas": cas, "category": category,
        "applications": apps, "aliases": aliases,
        "source": f"Lanjing Chemical Catalogue 2026 PR04D21, technical table p.{page}; user-authorized 2026-10-29",
    }


def preview(conn):
    results = []
    for spec in PRODUCTS:
        row = expected_product(spec)
        code = row["code"]
        existing = conn.execute("SELECT * FROM products WHERE UPPER(code)=UPPER(?)", (code,)).fetchone()
        profile = conn.execute("SELECT * FROM discovery_products WHERE UPPER(product_code)=UPPER(?)", (code,)).fetchone()
        clashes = conn.execute(
            """SELECT code,cas,aliases FROM products
               WHERE code<>? AND (
                 (cas IS NOT NULL AND TRIM(cas)<>'' AND TRIM(cas)=?)
                 OR INSTR(',' || UPPER(REPLACE(COALESCE(aliases,''),' ','')) || ',',
                          ',' || UPPER(?) || ',') > 0
               )""", (code, row["cas"], code)).fetchall()
        if clashes:
            raise RuntimeError(f"duplicate CAS/alias for {code}: {[dict(x) for x in clashes]}")
        if existing and any(existing[k] != row[k] for k in row):
            raise RuntimeError(f"existing {code} differs from approved catalogue: {dict(existing)}")
        if profile and not existing:
            raise RuntimeError(f"discovery profile exists without product master for {code}")
        results.append({"code": code, "cas": row["cas"], "category": row["category"],
                        "product": "exists" if existing else "add",
                        "discovery": "exists" if profile else "add"})
    return results


def apply(conn):
    results = preview(conn)
    before = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("products", "discovery_products")
    }
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for spec in PRODUCTS:
        row = expected_product(spec)
        conn.execute(
            """INSERT OR IGNORE INTO products
               (code,name,cas,category,applications,aliases,source)
               VALUES(:code,:name,:cas,:category,:applications,:aliases,:source)""", row)
        prof = DISCOVERY._catalog_profile(row)
        # Catalogue's BR-SBS is a brominated flame retardant for PS foam,
        # not an ordinary SBS elastomer or rubber processing chemical.
        if row["code"] == "BR-SBS":
            prof["generic"] = ["brominated flame retardant", "brominated SBS flame retardant"]
            prof["applications"] = ["PS foam", "flame retardant polystyrene foam"]
            prof["buyer_types"] = ["polystyrene foam manufacturer", "flame retardant compounder", "flame retardant distributor"]
            prof["negative"] = ["unmodified SBS elastomer", "non-brominated SBS rubber"]
        if row["code"] == "6PPD":
            prof["generic"] += ["rubber antiozonant", "anti-flex-cracking agent"]
        if row["code"] == "RD":
            prof["exact"] += ["antioxidant RD", "rubber antioxidant RD", "TMQ rubber antioxidant"]
            prof["exact"] = DISCOVERY._unique(x for x in prof["exact"] if x.upper() != "RD")
        data = (
            row["code"], prof["category"],
            json.dumps(DISCOVERY._unique(prof["exact"]), ensure_ascii=False),
            json.dumps(DISCOVERY._unique(prof["generic"]), ensure_ascii=False),
            json.dumps(DISCOVERY._unique(prof["applications"]), ensure_ascii=False),
            json.dumps(DISCOVERY._unique(prof["buyer_types"]), ensure_ascii=False),
            json.dumps(DISCOVERY._unique(prof["negative"]), ensure_ascii=False),
            stamp, stamp,
        )
        conn.execute("""INSERT OR IGNORE INTO discovery_products
            (product_code,category,exact_keywords_json,generic_keywords_json,
             application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
             is_active,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,1,?,?)""", data)
    after = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("products", "discovery_products")
    }
    expected_added = len([x for x in results if x["product"] == "add"])
    if after["products"] - before["products"] != expected_added:
        raise RuntimeError("unexpected products row count")
    expected_discovery = len([x for x in results if x["discovery"] == "add"])
    if after["discovery_products"] - before["discovery_products"] != expected_discovery:
        raise RuntimeError("unexpected discovery_products row count")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("foreign-key violation")
    for spec in PRODUCTS:
        code = spec[0]
        for t, field in (("products", "code"), ("discovery_products", "product_code")):
            if conn.execute(f"SELECT COUNT(*) FROM {t} WHERE {field}=?", (code,)).fetchone()[0] != 1:
                raise RuntimeError(f"missing or duplicate after import: {t}/{code}")
    return {"rows": results, "before": before, "after": after}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=PRODUCTION_DB)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup-dir", type=Path)
    args = ap.parse_args()
    path = args.db.resolve()
    if not args.apply:
        with sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True) as c:
            c.row_factory = sqlite3.Row
            print(json.dumps({"dry_run": True, "rows": preview(c)}, ensure_ascii=False, indent=2))
        return
    if path != PRODUCTION_DB.resolve() and not args.backup_dir:
        raise SystemExit("non-production DB requires explicit backup destination")
    backup_dir = args.backup_dir or ROOT / "backups" / (
        "lanjing_catalog_10_products_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    backup_dir.mkdir(parents=True, exist_ok=False)
    backup = backup_dir / "lanjing_crm_before.db"
    with sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True) as src:
        dst = sqlite3.connect(str(backup))
        try:
            src.backup(dst)
        finally:
            dst.close()
    c = sqlite3.connect(str(path), timeout=30)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("BEGIN IMMEDIATE")
        result = apply(c)
        c.commit()
        print(json.dumps({"applied": True, "backup": str(backup), **result}, ensure_ascii=False, indent=2))
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


if __name__ == "__main__":
    main()
