"""LJ-01 write boundary for Lanjing; never modifies Luoke or KD-01 files.

Explicit per-customer selection only. Historical customer contacts and
business events are referenced read-only, never copied as Lanjing progress.
"""
from __future__ import annotations
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

from db import IdGen
from customer_knowledge_service import history, KnowledgeQueryError
from lanjing_country_release_service import new_historical_selection_needs_review
from lanjing_country_release_service import register_new_country_authorization

WORK = Path(__file__).resolve().parent / "data/lanjing_crm.db"
COMPANY_ID = "LANJING"


class WorkspaceError(ValueError):
    pass


class _ClosingPGConn:
    """Wrap PGCompatConnection so `with _open() as conn:` commits and returns it to pool."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self._conn

    def __exit__(self, exc_type, exc, tb):
        try:
            self._conn.__exit__(exc_type, exc, tb)
        finally:
            self._conn.close()


def _open(*, writable=False, dbfile=None):
    from database_engine_config import selected_engine
    if selected_engine() == "postgresql" and dbfile is None:
        from database_runtime_factory import open_pg_connection
        return _ClosingPGConn(open_pg_connection(read_only=not writable))
    from database_engine_config import require_legacy_sqlite
    require_legacy_sqlite()
    path=Path(dbfile or WORK).resolve()
    # Fail closed for Luoke archive and shared-knowledge DBs. Production has a
    # fixed WORK path; tests may supply an explicitly isolated temporary DB.
    if path.name in {"luoke_crm.db", "customer_knowledge.db",
                     "lanjing_customer_knowledge.db"}:
        raise WorkspaceError("不能把洛可历史库或共享知识库用作澜晶业务数据库")
    if not path.exists():
        raise WorkspaceError("澜晶业务数据库尚未初始化")
    if writable:
        conn=sqlite3.connect(path, timeout=12)
        conn.execute("PRAGMA busy_timeout=12000")
    else:
        conn=sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=8)
        conn.execute("PRAGMA query_only=ON")
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def current_state(*, dbfile=None):
    with _open(dbfile=dbfile) as conn:
        config=dict(conn.execute(
            "SELECT company_id,legal_name,display_name,sender_email,"
            "operational_status,email_authenticated,outbound_enabled "
            "FROM lanjing_company_configuration WHERE company_id='LANJING'"
        ).fetchone())
        totals={k:conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for k,t in {
                    "customers":"customers","contacts":"contacts",
                    "outbound_emails":"email_outbox","whatsapp_messages":"whatsapp_outbox",
                    "tasks":"tasks","quotes":"quotes","samples":"opportunity_samples",
                    "opportunities":"sales_opportunities","historical_links":"lanjing_history_links",
                    "verified_first_touches":"lanjing_first_touch_receipts",
                }.items()}
    return {"ok":True,"company":"LANJING",
            "config":config,"totals":totals,
            "historical_business_rows_imported":0,
            "first_touch_policy":"one actual Lanjing introduction before any follow-up",
            "may_send_now":bool(config["outbound_enabled"] and config["email_authenticated"])}


def list_accounts(*, limit=100, dbfile=None):
    limit=max(1,min(int(limit),200))
    with _open(dbfile=dbfile) as conn:
        items=[dict(r) for r in conn.execute(
            "SELECT c.id,c.name,c.domain,c.country,c.customer_type,c.status,"
            "c.excluded,c.exclude_reason,c.created_at,"
            "l.legacy_customer_id,l.shared_identity_id,l.verified_at "
            "FROM customers c LEFT JOIN lanjing_history_links l "
            "ON l.lanjing_customer_id=c.id ORDER BY c.created_at DESC,c.id DESC LIMIT ?",
            (limit,)
        )]
    return {"ok":True,"company":"LANJING","accounts":items,"count":len(items)}


def next_lanjing_customer_id(conn, legacy_customer_id: str) -> str:
    """Do not reuse identical CUS ID across companies for the same relation."""
    generator = IdGen(conn, "customers", "CUS")
    candidate = generator.next()
    while candidate == legacy_customer_id:
        candidate = generator.next()
    return candidate


def select_historical_customer(*, identity_id, operator="web_human_selected",
                               knowledge_file=None, dbfile=None):
    if not (isinstance(identity_id,str)
            and identity_id.startswith("KID:CUS-")
            and identity_id[8:].isdigit()):
        raise WorkspaceError("必须选择准确匹配的共享客户 ID")
    info=history(identity_id,database=knowledge_file,max_evidence=20)
    old_id=info["company"]["legacy_customer_id"]
    # LJ-01 uses LUK-* as shared-ID alias (the canonical KD index uses KID:*).
    # Keep this consistent with the already-approved LJ-04 first batch.
    new_identity="LUK-"+old_id
    restrictions=info["restrictions"]
    hard=any(x["severity"]=="hard_block" for x in restrictions)
    manual=any(x["severity"]=="manual_review_hold" for x in restrictions)
    # Migration-only review is no longer a blanket company exclusion.
    # Russia, Iran, unknown country, company-wide hard stops, historical
    # non-customer placeholders and unresolved old mergers still require review.
    # Contact/email hard blocks remain in shared knowledge without being cleared.
    needs_review=new_historical_selection_needs_review(info["company"],restrictions)
    now=datetime.now(timezone.utc).isoformat()
    conn=_open(writable=True,dbfile=dbfile)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing=conn.execute(
            "SELECT c.id,c.name,c.status,c.excluded,l.legacy_customer_id "
            "FROM lanjing_history_links l JOIN customers c "
            "ON c.id=l.lanjing_customer_id WHERE l.legacy_customer_id=?",
            (old_id,)
        ).fetchone()
        if existing:
            return {"ok":True,"existing":True,"account":dict(existing),
                    "first_contacted":False,
                    "message":"澜晶客户已存在；不会再次建立或错误推进阶段"}
        company=info["company"]
        if not company["name"]:
            raise WorkspaceError("历史公司名称缺失，不能创建")
        cid=next_lanjing_customer_id(conn, old_id)
        conn.execute(
            "INSERT INTO customers"
            "(id,name,norm_name,domain,country,customer_type,status,"
            "excluded,exclude_reason,source_primary,source_ref,"
            "first_touch_at,last_touch_at,owner,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid,company["name"],"".join(ch for ch in company["name"].lower() if ch.isalnum()),
             company["domain"],company["country"],company["customer_type"],
             "待开发" if not needs_review else "待人工审核",
             int(needs_review),
             "需审查洛可历史联系限制（不代表澜晶已接触）" if needs_review else None,
             "shared_knowledge_luoke","LUOKE:"+old_id,
             None,None,"Alex Li",now,now),
        )
        conn.execute(
            "INSERT INTO lanjing_history_links"
            "(lanjing_customer_id,legacy_customer_id,shared_identity_id,"
            "verified_at,verified_by,linked_at) VALUES(?,?,?,?,?,?)",
            (cid,old_id,new_identity,now,operator[:100],now),
        )
        if not needs_review:
            register_new_country_authorization(
                conn,customer_id=cid,country=company["country"],
                legacy_customer_id=old_id,actor=operator[:100],now=now,
            )
        for entry in info["evidence"][:15]:
            conn.execute(
                "INSERT INTO lanjing_knowledge_usage_log"
                "(customer_id,shared_identity_id,legacy_evidence_ref,action,used_at,reviewer)"
                " VALUES(?,?,?,?,?,?)",
                (cid,new_identity,entry["evidence_id"],
                 "account_created_with_legacy_background",now,operator[:100]),
            )
        conn.commit()
        return {
            "ok":True,"existing":False,
            "account":{"id":cid,"name":company["name"],
                       "status":"待人工审核" if needs_review else "待开发",
                       "excluded":int(needs_review),
                       "legacy_customer_id":old_id,
                       "historical_evidence":len(info["evidence"][:15])},
            "lanjing_first_touch":"not_contacted",
            "historical_contact_authorization_not_assumed":True,
            "sending_enabled":False,
            "blocking_restrictions":sum(x["severity"]=="hard_block" for x in restrictions),
            "manual_review_restrictions":sum(x["severity"]=="manual_review_hold" for x in restrictions),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
