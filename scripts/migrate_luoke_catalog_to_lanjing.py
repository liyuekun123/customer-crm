#!/usr/bin/env python3
"""Copy immutable Luoke product master data to Lanjing's ORIGINAL CRM.

This transfers only 'products' plus missing 'discovery_products' rules.
Never copies contacts, customer progress, email/WA history, quotations or pricing.
Source is SHA256-verified FZ-01 archive, not mutable original runtime DB.
Destination is snapshotted online before writing, and inserts are transactional.
Repeat runs are idempotent; conflicts fail closed rather than overwriting newer
Lanjing product fields. Existing Lanjing discovery configurations stay put.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_DIR = ROOT / "backups/luoke_archive"
OLD_FILE = ARCHIVE_DIR / "luoke_crm.db"
OLD_MANIFEST = ARCHIVE_DIR / "manifest.json"
TARGET = ROOT / "server/data/lanjing_crm.db"
FREEZE_MARKER = ROOT / "server/data/luoke_frozen.json"
BACKUP_ROOT = ROOT / "backups"
PRODUCT_COLUMNS = ("code","name","cas","category","applications","aliases","source")
DISCOVERY_COLUMNS = (
    "product_code","category","exact_keywords_json","generic_keywords_json",
    "application_keywords_json","buyer_type_keywords_json",
    "negative_keywords_json","is_active","created_at","updated_at",
)
FORBIDDEN_TABLES = (
    "customers", "contacts", "events", "tasks", "email_outbox", "whatsapp_outbox",
    "quotes", "sales_opportunities", "opportunity_samples",
)


def digest(path: Path) -> str:
    hash = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hash.update(chunk)
    return hash.hexdigest()


def verified_source() -> sqlite3.Connection:
    if not FREEZE_MARKER.exists():
        raise RuntimeError("Luoke permanent freeze marker missing; refusing catalog migration")
    if not OLD_FILE.is_file() or not OLD_MANIFEST.is_file():
        raise RuntimeError("FZ-01 final source snapshot or manifest missing")
    manifest = json.loads(OLD_MANIFEST.read_text(encoding="utf8"))
    info = manifest["snapshots"]["luoke_crm"]
    if manifest.get("final_archive") is not True or digest(OLD_FILE) != info["sha256"]:
        raise RuntimeError("Luoke FZ-01 source archive hash invalid; abort")
    src = sqlite3.connect(OLD_FILE.resolve().as_uri() + "?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    src.execute("PRAGMA query_only = ON")
    return src


def rows(conn: sqlite3.Connection, table: str, columns: tuple[str,...]) -> list[tuple]:
    expr=", ".join('"' + c + '"' for c in columns)
    return [tuple(r) for r in conn.execute(f'SELECT {expr} FROM "{table}" ORDER BY 1')]


def db_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {table:conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            for table in (*FORBIDDEN_TABLES, "products", "discovery_products")}


def safe_target() -> sqlite3.Connection:
    if not TARGET.is_file() or TARGET.resolve() == OLD_FILE.resolve():
        raise RuntimeError("Lanjing destination missing or points to Luoke archive")
    db = sqlite3.connect(TARGET, timeout=30)
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        db.close()
        raise RuntimeError("Lanjing DB integrity failed before migration")
    return db


def make_backup(conn: sqlite3.Connection) -> tuple[Path, Path]:
    stamp=datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir=BACKUP_ROOT / f"lanjing_product_catalog_migration_{stamp}"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    os.chmod(backup_dir,0o700)
    destination=backup_dir / "lanjing_crm_before_products.db"
    with sqlite3.connect(destination) as snapshot:
        conn.backup(snapshot)
        assert snapshot.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    os.chmod(destination,0o600)
    return backup_dir, destination


def migrate(*, apply: bool = False) -> dict:
    with verified_source() as old, safe_target() as new:
        source_products=rows(old, "products", PRODUCT_COLUMNS)
        source_rules=rows(old, "discovery_products", DISCOVERY_COLUMNS)
        if len(source_products) < 1:
            raise RuntimeError("No products in verified historic catalog")
        before_counts=db_counts(new)
        target_products=rows(new, "products", PRODUCT_COLUMNS)
        target_rule_map={r[0]:r for r in rows(new,"discovery_products",DISCOVERY_COLUMNS)}
        existing_products={r[0]:r for r in target_products}
        conflicts=[row[0] for row in source_products
                   if row[0] in existing_products and row != existing_products[row[0]]]
        if conflicts:
            raise RuntimeError(f"Lanjing product conflicts, manual review required: {conflicts[:15]}")
        additions=[r for r in source_products if r[0] not in existing_products]
        rule_additions=[r for r in source_rules if r[0] not in target_rule_map]
        changed_rule_codes=[r[0] for r in source_rules if
                            r[0] in target_rule_map and r[1:-2]!=target_rule_map[r[0]][1:-2]]
        product_codes=set(r[0] for r in source_products)
        # Validate the entire product catalog and archive metadata before writes.
        if len(product_codes)!=len(source_products):
            raise RuntimeError("Duplicate source catalog codes")
        for row in source_rules:
            for keyword_column in range(2,7):
                if not isinstance(json.loads(row[keyword_column]),list):
                    raise RuntimeError(f"Discovery rule {row[0]} keyword field invalid")
        if not apply:
            return {
                "mode":"dry_run","safe":True,
                "source_products":len(source_products),"source_rules":len(source_rules),
                "lanjing_current_products":len(target_products),
                "lanjing_current_discovery_rules":len(target_rule_map),
                "product_insertions":len(additions),
                "discovery_rule_insertions":len(rule_additions),
                "preserved_existing_lanjing_rules":len(target_rule_map),
                "differing_preserved_rules":changed_rule_codes,
                "excluded_tables":list(FORBIDDEN_TABLES),
            }
        backup_dir, backup_file=make_backup(new)
        try:
            new.execute("BEGIN IMMEDIATE")
            cproduct=", ".join(PRODUCT_COLUMNS)
            cdisc=", ".join(DISCOVERY_COLUMNS)
            new.executemany(
                f"INSERT INTO products ({cproduct}) VALUES ({','.join('?' for _ in PRODUCT_COLUMNS)})",
                additions,
            )
            new.executemany(
                f"INSERT INTO discovery_products ({cdisc}) VALUES ({','.join('?' for _ in DISCOVERY_COLUMNS)})",
                rule_additions,
            )
            merged_products=rows(new,"products",PRODUCT_COLUMNS)
            product_map={r[0]:r for r in merged_products}
            for row in source_products:
                if product_map[row[0]]!=row:
                    raise RuntimeError(f"Product field mismatch in destination: {row[0]}")
            discovery_map={r[0]:r for r in rows(new,"discovery_products",DISCOVERY_COLUMNS)}
            for row in source_rules:
                if row[0] not in discovery_map:
                    raise RuntimeError(f"Discovery rule missing: {row[0]}")
            for code,row in target_rule_map.items():
                if discovery_map[code] != row:
                    raise RuntimeError(f"Existing Lanjing discovery rule unexpectedly changed: {code}")
            after_counts=db_counts(new)
            for table in FORBIDDEN_TABLES:
                if before_counts[table]!=after_counts[table]:
                    raise RuntimeError(f"Business/history table unexpectedly changed: {table}")
            fk=new.execute("PRAGMA foreign_key_check").fetchall()
            if fk:
                raise RuntimeError(f"Invalid foreign keys: {fk[:3]}")
            new.commit()
        except Exception:
            new.rollback()
            raise
        if new.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Integrity check failed after catalog commit; restore backup!")
        result = {
            "ok":True,
            "company":"LANJING",
            "source_archive_sha256":digest(OLD_FILE),
            "source_product_count":len(source_products),
            "products_inserted":len(additions),
            "products_total":after_counts["products"],
            "discovery_profiles_inserted":len(rule_additions),
            "discovery_profiles_total":after_counts["discovery_products"],
            "preserved_lanjing_existing_rules":len(target_rule_map),
            "preserved_different_existing_rules":changed_rule_codes,
            "business_and_history_tables_unchanged":True,
            "luoke_archive_not_modified":True,
            "backup":str(backup_file),
            "completed_at":datetime.now(timezone.utc).isoformat(),
        }
        audit=backup_dir/"product_migration_manifest.json"
        audit.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
        os.chmod(audit,0o600)
        return result


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    try:print(json.dumps(migrate(apply=args.apply),ensure_ascii=False,indent=2))
    except Exception as error:
        print(f"MIGRATION_FAILED: {error}",file=sys.stderr)
        raise
