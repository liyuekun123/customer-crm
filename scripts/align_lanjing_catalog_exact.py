#!/usr/bin/env python3
"""Exact alignment of Lanjing product reference rows to the frozen Luoke.

Source is FZ-01 SHA256-verified archive; only products/discovery_products
can change. No customer history, quotes, business workflows or mail queues.
"""
from __future__ import annotations
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
SRC=ROOT/"backups/luoke_archive/luoke_crm.db"
MANIFEST=ROOT/"backups/luoke_archive/manifest.json"
TARGET=ROOT/"server/data/lanjing_crm.db"
FREEZE=ROOT/"server/data/luoke_frozen.json"
GUARDED={
    "customers","contacts","events","tasks","email_outbox","whatsapp_outbox",
    "quotes","sales_opportunities","opportunity_samples",
    "prospect_candidates","lanjing_history_links","lanjing_first_touch_receipts",
}


def _digest(p: Path) -> str:
    d=hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda:f.read(2*1024*1024),b""):
            d.update(block)
    return d.hexdigest()


def _dataset(conn: sqlite3.Connection, table: str) -> list[tuple]:
    return conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()


def _all_other_counts(conn: sqlite3.Connection) -> dict[str,int]:
    return {table:conn.execute('SELECT COUNT(*) FROM "'+table+'"').fetchone()[0]
            for table in GUARDED}


def align() -> dict:
    if not FREEZE.is_file():
        raise RuntimeError("Luoke freeze marker missing")
    if SRC.resolve()==TARGET.resolve():
        raise RuntimeError("Source and destination cannot be same")
    manifest=json.loads(MANIFEST.read_text(encoding="utf8"))
    sha=_digest(SRC)
    if (not manifest.get("final_archive")
        or sha!=manifest["snapshots"]["luoke_crm"]["sha256"]):
        raise RuntimeError("Source archive integrity/hash failed")
    stamp=datetime.now().strftime("%Y%m%d_%H%M%S")
    folder=ROOT/"backups"/("lanjing_product_catalog_exact_"+stamp)
    folder.mkdir(parents=True,mode=0o700)
    os.chmod(folder,0o700)
    backup=folder/"lanjing_crm_pre_exact.db"
    with sqlite3.connect(SRC.resolve().as_uri()+"?mode=ro",uri=True) as old,sqlite3.connect(TARGET,timeout=30) as new:
        old.execute("PRAGMA query_only=ON")
        new.execute("PRAGMA foreign_keys=ON")
        with sqlite3.connect(backup) as snap:
            new.backup(snap)
            assert snap.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        os.chmod(backup,0o600)
        counts_before=_all_other_counts(new)
        source_products=_dataset(old,"products")
        source_rules=_dataset(old,"discovery_products")
        target_products=_dataset(new,"products")
        target_rules=_dataset(new,"discovery_products")
        if len(source_products)!=79 or len(source_rules)!=79:
            raise RuntimeError("Unexpected source catalog count")
        if [x[0] for x in source_products]!=[x[0] for x in target_products]:
            raise RuntimeError("Catalog product codes diverged: manual identity review required")
        if [x[0] for x in source_rules]!=[x[0] for x in target_rules]:
            raise RuntimeError("Catalog discovery rule codes diverged")
        changed_products=sum(1 for s,d in zip(source_products,target_products) if s!=d)
        changed_rules=sum(1 for s,d in zip(source_rules,target_rules) if s!=d)
        fields_products=[r[1] for r in old.execute("PRAGMA table_info(products)")]
        fields_rules=[r[1] for r in old.execute("PRAGMA table_info(discovery_products)")]
        if fields_products!=[r[1] for r in new.execute("PRAGMA table_info(products)")]:
            raise RuntimeError("Product schema mismatch")
        if fields_rules!=[r[1] for r in new.execute("PRAGMA table_info(discovery_products)")]:
            raise RuntimeError("Discovery schema mismatch")
        new.execute("BEGIN IMMEDIATE")
        try:
            for table,fields,source,target in (
                ("products",fields_products,source_products,target_products),
                ("discovery_products",fields_rules,source_rules,target_rules),
            ):
                update=", ".join('"'+col+'"=?' for col in fields[1:])
                sql='UPDATE "'+table+'" SET '+update+' WHERE "'+fields[0]+'"=?'
                changed=[(*row[1:],row[0]) for row,cur in zip(source,target) if row!=cur]
                if changed:new.executemany(sql,changed)
                if _dataset(old,table)!=_dataset(new,table):
                    raise RuntimeError(f"Exact equality assertion failed: {table}")
            if _all_other_counts(new)!=counts_before:
                raise RuntimeError("Business tables unexpectedly changed")
            if new.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Lanjing foreign-key check failed")
            new.commit()
        except Exception:
            new.rollback()
            raise
        if new.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise RuntimeError("Post-commit integrity check failed; restore backup")
    report={
        "ok":True,"scope":"LANJING products & discovery_products ONLY",
        "source_immutable_archive_sha256":sha,
        "products_exact_equal":True,"discovery_profiles_exact_equal":True,
        "products_count":len(source_products),"discovery_profiles_count":len(source_rules),
        "products_changed":changed_products,"discovery_rows_changed":changed_rules,
        "non_product_business_row_counts_unchanged":True,
        "source_luoke_archive_unchanged":True,
        "prechange_backup":str(backup),
        "at_utc":datetime.now(timezone.utc).isoformat(),
    }
    receipt=folder/"exact_alignment_manifest.json"
    receipt.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
    os.chmod(receipt,0o600)
    return report

if __name__=="__main__":
    print(json.dumps(align(),ensure_ascii=False,indent=2))
