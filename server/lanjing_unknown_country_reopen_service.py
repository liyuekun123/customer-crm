"""One-time human-directed reopening of migration-held existing accounts.

Unknown country gets research-only status (not permission to contact).
Old Luoke internal competition is not a Lanjing company-level stop; POLITEM
returns to Lanjing's prospective follow-up workflow. Historical identity
mismatches and a non-customer internal test stay in separate review states.
"""
from __future__ import annotations
import sqlite3
from datetime import datetime,timezone

from lanjing_country_release_service import MIGRATION_REASON,VERSION as RELEASE_VERSION
from services import log_change

VERSION="lanjing-owner-unknown-country-reopen-v1"
POLITEM_ID="CUS-0039"

def plan(conn):
    rows=[dict(x) for x in conn.execute(
       """SELECT id,name,country,status,excluded,exclude_reason,lifecycle_state,
          lifecycle_source,merged_into FROM customers
          WHERE excluded=1 AND COALESCE(merged_into,'')='' ORDER BY id""")]
    entries=[]
    for row in rows:
        if row["exclude_reason"]!=MIGRATION_REASON or row["status"]!="待人工审核":continue
        if not str(row.get("country") or "").strip():
            entries.append({**row,"new_status":"待背调","reason":"unknown_country_research_not_exclusion"})
        elif row["id"]==POLITEM_ID and row["country"]=="土耳其":
            entries.append({**row,"new_status":"待开发","reason":"historical_luoke_iris_coordination_no_longer_applies"})
    return {"version":VERSION,"reopen":entries,"count":len(entries),"read_only":True}

def apply(conn,*,actor="owner_manual_explicit_instruction"):
    conn.execute("BEGIN IMMEDIATE")
    try:
        plan_result=plan(conn)
        conn.execute(
           """CREATE TABLE IF NOT EXISTS lanjing_owner_unknown_reopen_audit(
                customer_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                old_excluded INTEGER NOT NULL,old_status TEXT,
                old_reason TEXT,old_lifecycle_state TEXT,old_lifecycle_source TEXT,
                new_status TEXT NOT NULL,release_basis TEXT NOT NULL,
                actor TEXT NOT NULL,reopened_at TEXT NOT NULL
              )"""
        )
        now=datetime.now(timezone.utc).isoformat(timespec="seconds")
        changed=[]
        for row in plan_result["reopen"]:
            cid=row["id"]
            new_status=row["new_status"]
            result=conn.execute(
                """UPDATE customers SET excluded=0,exclude_reason=NULL,
                   status=?,lifecycle_state=?,lifecycle_source=?,
                   lifecycle_updated_at=?,updated_at=?
                   WHERE id=? AND excluded=1 AND status='待人工审核'
                     AND exclude_reason=? AND COALESCE(merged_into,'')='' """,
                (new_status,"research" if new_status=="待背调" else "prospect",
                 VERSION,now,now,cid,MIGRATION_REASON),
            )
            if result.rowcount!=1:raise RuntimeError("reopen state changed: "+cid)
            conn.execute(
               """INSERT INTO lanjing_owner_unknown_reopen_audit
                 (customer_id,name,old_excluded,old_status,old_reason,
                  old_lifecycle_state,old_lifecycle_source,new_status,
                  release_basis,actor,reopened_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (cid,row["name"],row["excluded"],row["status"],row["exclude_reason"],
                row["lifecycle_state"],row["lifecycle_source"],
                new_status,row["reason"],actor,now),
            )
            if cid==POLITEM_ID:
                legacy=conn.execute(
                    "SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
                    (cid,),
                ).fetchone()
                if not legacy:raise RuntimeError("POLITEM Luoke identity link missing")
                conn.execute(
                    """INSERT INTO lanjing_country_release_audit
                       (customer_id,country,legacy_customer_id,old_excluded,
                        old_exclude_reason,old_status,old_lifecycle_state,
                        old_lifecycle_source,release_policy,actor,released_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (cid,"土耳其",legacy[0],row["excluded"],row["exclude_reason"],row["status"],
                     row["lifecycle_state"],row["lifecycle_source"],
                     RELEASE_VERSION,actor,now),
                )
            log_change(conn,"customers",cid,"excluded","1","0",
                       reason=row["reason"]+"；仅客户级解禁，历史邮箱禁发保留",
                       actor=actor)
            changed.append({"id":cid,"status":new_status,"basis":row["reason"]})
        conn.commit()
        return {"ok":True,"reopened_count":len(changed),"reopened":changed,"sent":False}
    except Exception:
        conn.rollback()
        raise
