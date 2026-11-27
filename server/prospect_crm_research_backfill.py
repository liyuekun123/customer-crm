"""Idempotent repair of verified, already-promoted CRM prospect profiles.

Read-only by default. --apply may only fill empty CRM profile_md values and
create the missing customer research snapshot. It never changes ownership,
customer status, contacts, evidence, approval, schedules or outbox.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from db import now_str
import prospect_crm_research_transfer as TRANSFER
import services as AUDIT


def eligible_rows(conn):
    """Both directions of the exact source link must match before any write."""
    return [dict(r) for r in conn.execute(
        """SELECT c.id customer_id,c.source_ref candidate_id,c.profile_md,
                  c.notes,c.owner_user_id
           FROM customers c JOIN prospect_candidates p
             ON p.id=c.source_ref AND p.crm_customer_id=c.id
           WHERE c.source_primary='Prospect Discovery'
             AND p.discovery_status='promoted_to_crm'
           ORDER BY c.id""")]


def archive_available(conn):
    return bool(conn.execute(
        """SELECT 1 FROM sqlite_master WHERE type='table'
           AND name='crm_prospect_research_snapshots'""").fetchone())


def repair(conn, *, apply=False):
    rows=eligible_rows(conn)
    if apply and not archive_available(conn):
        raise RuntimeError("research snapshot schema missing: run the normal CRM schema migration first")
    result={
        "source_link_verified":len(rows),
        "profiles_created":0,"snapshots_created":0,
        "profile_preexisting":0,"snapshot_preexisting":0,
        "mode":"apply" if apply else "dry_run",
        "customer_ids":[x["customer_id"] for x in rows],
    }
    for row in rows:
        cid,pid=row["customer_id"],row["candidate_id"]
        needs_profile=not str(row.get("profile_md") or "").strip()
        if archive_available(conn):
            previous=conn.execute(
                "SELECT candidate_id FROM crm_prospect_research_snapshots WHERE customer_id=?",
                (cid,)).fetchone()
            if previous and previous["candidate_id"]!=pid:
                raise RuntimeError("snapshot linked to wrong prospect: "+cid)
            needs_snapshot=previous is None
        else:
            needs_snapshot=True
        result["profiles_created" if needs_profile else "profile_preexisting"]+=1
        result["snapshots_created" if needs_snapshot else "snapshot_preexisting"]+=1
        if not apply or not (needs_profile or needs_snapshot):
            continue
        candidate=dict(conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?",(pid,)).fetchone())
        evidence=[dict(x) for x in conn.execute(
            "SELECT * FROM prospect_evidence WHERE candidate_id=? ORDER BY created_at,id",(pid,))]
        matches=[dict(x) for x in conn.execute(
            "SELECT * FROM prospect_product_matches WHERE candidate_id=? ORDER BY match_score DESC,product_code",(pid,))]
        prepared=TRANSFER.prepare(
            conn,candidate,evidence,matches,actor_user_id=row.get("owner_user_id"),
            promotion_note=row.get("notes") or "")
        if needs_snapshot:
            TRANSFER.persist(conn,cid,pid,prepared)
        if needs_profile:
            changed=conn.execute(
                """UPDATE customers SET profile_md=?,updated_at=?
                   WHERE id=? AND source_primary='Prospect Discovery'
                     AND source_ref=?
                     AND (profile_md IS NULL OR trim(profile_md)='')""",
                (prepared["profile_md"],now_str(),cid,pid)).rowcount
            if changed!=1:
                raise RuntimeError("CRM profile changed concurrently; backfill rolled back: "+cid)
            AUDIT.log_change(conn,"customers",cid,"profile_md",None,
                             prepared["profile_md"],
                             reason="历史潜客研究资料安全补全；来源 "+pid+
                                    "，原始证据独立快照留存；未产生沟通或发信",
                             actor="prospect_research_backfill")
    return result


def main():
    ap=argparse.ArgumentParser(description="Read-only preview unless --apply is explicit")
    ap.add_argument("--db",required=True)
    ap.add_argument("--apply",action="store_true")
    args=ap.parse_args()
    db=Path(args.db).expanduser().resolve(strict=True)
    if not db.is_file():
        raise SystemExit("SQLite database not found")
    with sqlite3.connect(str(db),timeout=20) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        if args.apply:
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("PRAGMA query_only=ON")
        report=repair(conn,apply=args.apply)
        if args.apply:
            conn.commit()
        print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
