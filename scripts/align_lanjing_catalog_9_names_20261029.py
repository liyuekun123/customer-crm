#!/usr/bin/env python3
"""Unify nine Lanjing CRM grades with the approved 2026 catalogue.

Only product master data, discovery configuration and their typed references may
change. Historical communications, run snapshots and customer records are not
rewritten. --apply makes a SQLite online backup before a single transaction.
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
import prospect_discovery_seed as SEED  # noqa: E402

DB = ROOT / "server/data/lanjing_crm.db"
SOURCE = "Lanjing Chemical Product Catalogue 2026 (PR04D21); legacy CRM grade retained as alias"

# old primary code, new canonical code, exact catalogue display label, category, CAS
SPEC = [
    ("AO-264", "AO-264", "AO-264(BHT)", "抗氧剂", "128-37-0"),
    ("AO-DSTDP", "AO-DSTDP", "AO-DSTDP(PS802)", "抗氧剂", "693-36-7"),
    ("BP-12", "BP-12", "BP-12/UV-531", "紫外线吸收剂", "1843-05-6"),
    ("UV-3035", "Etocrylene", "Etocrylene", "紫外线吸收剂", "5232-99-5"),
    ("UV-2020", "HALS-2020", "HALS-2020", "受阻胺光稳定剂", "192268-64-7"),
    ("UV-3346", "HALS-3346", "HALS-3346", "受阻胺光稳定剂", "82451-48-7"),
    ("UV-4050", "HALS-4050", "HALS-4050", "受阻胺光稳定剂", "124172-53-8"),
    ("LS-1198", "INHIBITOR-701", "INHIBITOR-701", "阻聚剂", "2226-96-2"),
    ("AO-900", "AO-B900", "AO-B900", "复配", None),
]

DISPLAY_ALIASES = {
    "AO-264": ["BHT"],
    "AO-DSTDP": ["PS802"],
    "BP-12": ["UV-531"],
    "Etocrylene": ["UV-3035"],
    "HALS-2020": ["UV-2020"],
    "HALS-3346": ["UV-3346"],
    "HALS-4050": ["UV-4050"],
    "INHIBITOR-701": ["LS-1198"],
    "AO-B900": ["AO-900"],
}


def unique(values):
    out, seen = [], set()
    for v in values:
        v = str(v or "").strip()
        if v and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


def aliases(raw):
    return [s.strip() for s in str(raw or "").replace("，", ",").split(",") if s.strip()]


def current(conn):
    return {r["code"]: dict(r) for r in conn.execute("SELECT * FROM products")}


def plan(conn):
    products = current(conn)
    result = []
    for old, new, label, category, cas in SPEC:
        a, b = products.get(old), products.get(new)
        if old != new and a and b:
            raise RuntimeError(f"collision: old and new product codes both exist: {old}/{new}")
        row = a or b
        if not row:
            raise RuntimeError(f"missing product: {old}/{new}")
        if str(row["cas"] or "") != str(cas or ""):
            raise RuntimeError(f"CAS mismatch {old}: {row['cas']} != {cas}")
        result.append({"old": old, "new": new, "name": label, "category": category,
                       "action": "rename" if old != new and a else
                                 "update" if (row["name"] != label or row["category"] != category) else "verify"})
    return result


def update_profile(conn, old, new, row, now):
    """Keep legacy exact grade tokens but remove incorrect UV-category evidence."""
    d = conn.execute("SELECT * FROM discovery_products WHERE product_code=?", (old,)).fetchone()
    if old == "BP-12" and not d:
        # UV-531 is an intentionally established discovery alias of BP-12.
        d = conn.execute("SELECT * FROM discovery_products WHERE product_code='UV-531'").fetchone()
    if not d:
        return
    d = dict(d)
    dcode = d["product_code"]
    if new != old and dcode != new:
        if conn.execute("SELECT 1 FROM discovery_products WHERE product_code=?", (new,)).fetchone():
            raise RuntimeError(f"discovery code collision: {new}")
    generated = SEED._catalog_profile(row)
    old_cat = d["category"]
    needs_recategorize = old_cat != generated["category"]
    if needs_recategorize:
        # Old phrases e.g. "UV-2020 UV absorber" are no longer valid claims.
        exact = generated["exact"]
        generic = generated["generic"]
        applications = generated["applications"]
        buyers = generated["buyer_types"]
    else:
        exact = json.loads(d["exact_keywords_json"] or "[]") + generated["exact"]
        generic = json.loads(d["generic_keywords_json"] or "[]")
        applications = json.loads(d["application_keywords_json"] or "[]")
        buyers = json.loads(d["buyer_type_keywords_json"] or "[]")
    fields = (
        generated["category"], json.dumps(unique(exact), ensure_ascii=False),
        json.dumps(unique(generic), ensure_ascii=False),
        json.dumps(unique(applications), ensure_ascii=False),
        json.dumps(unique(buyers), ensure_ascii=False), now,
    )
    if old == new or dcode == new or dcode == "UV-531":
        conn.execute("""UPDATE discovery_products SET category=?,exact_keywords_json=?,
            generic_keywords_json=?,application_keywords_json=?,
            buyer_type_keywords_json=?,updated_at=? WHERE product_code=?""",
                     (*fields, dcode))
        return
    conn.execute("""INSERT INTO discovery_products(
        product_code,category,exact_keywords_json,generic_keywords_json,
        application_keywords_json,buyer_type_keywords_json,negative_keywords_json,
        is_active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (new, *fields[:5], d["negative_keywords_json"], d["is_active"], d["created_at"], now))
    for t in ("prospect_product_matches", "prospect_evidence", "discovery_market_references"):
        conn.execute(f"UPDATE {t} SET product_code=? WHERE product_code=?", (new, old))
    conn.execute("DELETE FROM discovery_products WHERE product_code=?", (old,))


def align(conn):
    """Single caller-owned transaction; safe to repeat after success."""
    before = plan(conn)
    counts_before = (conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                     conn.execute("SELECT COUNT(*) FROM discovery_products").fetchone()[0])
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for old, new, label, category, cas in SPEC:
        src = conn.execute("SELECT * FROM products WHERE code=?", (old,)).fetchone()
        if not src:
            src = conn.execute("SELECT * FROM products WHERE code=?", (new,)).fetchone()
        raw = dict(src)
        revised_aliases = ",".join(unique(aliases(raw["aliases"]) + DISPLAY_ALIASES[new]))
        if old != new and raw["code"] == old:
            conn.execute("""INSERT INTO products(code,name,cas,category,applications,aliases,source)
                VALUES(?,?,?,?,?,?,?)""",
                (new, label, cas, category, raw["applications"], revised_aliases, SOURCE))
            if conn.execute("SELECT 1 FROM opportunity_samples WHERE product_code=?", (old,)).fetchone():
                conn.execute("UPDATE opportunity_samples SET product_code=? WHERE product_code=?", (new, old))
        else:
            conn.execute("""UPDATE products SET name=?,category=?,aliases=?,source=?
                WHERE code=?""", (label, category, revised_aliases, SOURCE, new))
        product = dict(conn.execute("SELECT * FROM products WHERE code=?", (new,)).fetchone())
        update_profile(conn, old, new, product, now)
        if old != new:
            for table in ("quotes", "lanjing_retained_product_evidence"):
                conn.execute(f"UPDATE {table} SET product_code=? WHERE product_code=?", (new, old))
            conn.execute("DELETE FROM products WHERE code=?", (old,))
    after = plan(conn)
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("foreign key violation after alignment")
    counts_after = (conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM discovery_products").fetchone()[0])
    if counts_after != counts_before:
        raise RuntimeError(f"product/discovery count changed unexpectedly: {counts_before} -> {counts_after}")
    return {"before": before, "after": after}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DB)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    path = args.db.resolve()
    if not args.apply:
        with sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            print(json.dumps({"dry_run": True, "plan": plan(conn)}, ensure_ascii=False, indent=2))
        return
    if path != DB.resolve() and not args.backup_dir:
        # Mock fixture tests call align() directly; never accept an implicit live path.
        raise SystemExit("explicit --backup-dir required for non-default DB")
    backup_dir = args.backup_dir or ROOT / "backups" / ("lanjing_catalog_9_names_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    backup_dir.mkdir(parents=True, exist_ok=False)
    backup_path = backup_dir / "lanjing_crm_before.db"
    with sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True) as src:
        dst = sqlite3.connect(str(backup_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        result = align(conn)
        conn.commit()
        print(json.dumps({"applied": True, "backup": str(backup_path),
                          "result": result}, ensure_ascii=False, indent=2))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
