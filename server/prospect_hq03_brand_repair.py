"""Repair one legacy-brand phrase in generated HQ-03 prospect evidence.

Read-only by default. Only HQ-03-generated P1 application-inference text and
source-linked CRM research profiles may be changed. Original immutable
customer research snapshots retain their old bytes and SHA-256 audit hash.
No candidate status, owner, contact, quote, approval or outbox is modified.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import services as AUDIT

OLD = "官网明确生产/应用场景与洛可产品类别有直接配方兼容性；属于应用推断，不是采购/进口证明"
NEW = "官网生产/应用场景与澜晶供应的助剂类别存在潜在应用关联；仅为应用推断，未经客户确认采购、进口或实际配方适配"


def repair(conn: sqlite3.Connection, *, apply: bool = False) -> dict:
    import database_access as DB_ACCESS
    generated = [dict(r) for r in conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT id,candidate_id,source_url,raw_text,metadata_json
           FROM prospect_evidence
           WHERE evidence_type='purchase_signal'
             AND provenance='hq03:purchase:v1'
             AND (instr(raw_text,?)>0 OR instr(metadata_json,?)>0)
           ORDER BY id""",
            pg="""SELECT id,candidate_id,source_url,raw_text,metadata_json
           FROM prospect_evidence
           WHERE evidence_type='purchase_signal'
             AND provenance='hq03:purchase:v1'
             AND (pg_catalog.strpos(COALESCE(raw_text,''),?)>0
                  OR pg_catalog.strpos(COALESCE(metadata_json,''),?)>0)
           ORDER BY id""",
        ), (OLD, OLD))]
    profiles = [dict(r) for r in conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT c.id,c.source_ref,c.profile_md
           FROM customers c JOIN prospect_candidates p
             ON p.id=c.source_ref AND p.crm_customer_id=c.id
           WHERE c.source_primary='Prospect Discovery'
             AND instr(c.profile_md,?)>0
           ORDER BY c.id""",
            pg="""SELECT c.id,c.source_ref,c.profile_md
           FROM customers c JOIN prospect_candidates p
             ON p.id=c.source_ref AND p.crm_customer_id=c.id
           WHERE c.source_primary='Prospect Discovery'
             AND pg_catalog.strpos(COALESCE(c.profile_md,''),?)>0
           ORDER BY c.id""",
        ), (OLD,))]
    result = {
        "mode": "apply" if apply else "dry_run",
        "generated_p1_evidence": len(generated),
        "linked_crm_profiles": len(profiles),
        "profile_customer_ids": [row["id"] for row in profiles],
        "immutable_research_snapshots_changed": 0,
    }
    if not apply:
        return result
    for row in generated:
        raw=row["raw_text"] or ""
        meta=row["metadata_json"] or ""
        obj=json.loads(meta)
        if not isinstance(obj, dict) or obj.get("level")!="P1":
            raise RuntimeError("unexpected non-P1 HQ-03 evidence; rollback "+row["id"])
        strongest=obj.get("strongest")
        if not isinstance(strongest, dict) or strongest.get("relation")!="application_implied_need":
            raise RuntimeError("unexpected purchase provenance; rollback "+row["id"])
        revised_raw=raw.replace(OLD, NEW)
        revised_meta=meta.replace(OLD, NEW)
        if conn.execute(
            """UPDATE prospect_evidence SET raw_text=?,metadata_json=?
               WHERE id=? AND candidate_id=? AND provenance='hq03:purchase:v1'
                 AND raw_text=? AND metadata_json=?""",
            (revised_raw,revised_meta,row["id"],row["candidate_id"],raw,meta)
        ).rowcount!=1:
            raise RuntimeError("concurrent HQ-03 evidence change; rollback "+row["id"])
        for field,before,after in (
            ("raw_text",raw,revised_raw),("metadata_json",meta,revised_meta)
        ):
            AUDIT.log_change(
                conn,"prospect_evidence",row["id"],field,before,after,
                reason="HQ-03 自动生成文案误用洛可品牌；纠正为澜晶并撤回未经验证的配方兼容性声称；P1 分级不变",
                actor="hq03_brand_repair",
                evidence={"candidate_id":row["candidate_id"],"source_url":row["source_url"]},
            )
    for row in profiles:
        before=row["profile_md"]
        after=before.replace(OLD,NEW)
        if conn.execute(
            """UPDATE customers SET profile_md=?
               WHERE id=? AND source_primary='Prospect Discovery' AND source_ref=?
                 AND profile_md=?""",
            (after,row["id"],row["source_ref"],before)
        ).rowcount!=1:
            raise RuntimeError("CRM profile changed concurrently; rollback "+row["id"])
        AUDIT.log_change(
            conn,"customers",row["id"],"profile_md",before,after,
            reason="仅纠正自动入库背调中的 HQ-03 旧品牌文案；原始研究快照保持不可变",
            actor="hq03_brand_repair",
            evidence={"candidate_id":row["source_ref"]},
        )
    return result


def main():
    parser=argparse.ArgumentParser(description="Read-only unless --apply is explicitly provided")
    parser.add_argument("--db",required=True)
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    path=Path(args.db).expanduser().resolve(strict=True)
    with sqlite3.connect(str(path),timeout=20) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        if args.apply:
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("PRAGMA query_only=ON")
        result=repair(conn,apply=args.apply)
        if args.apply:
            conn.commit()
        print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
