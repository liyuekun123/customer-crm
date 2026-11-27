"""Conservative migration-review release for existing Lanjing CRM customers.

Account-level exclusion caused solely by cross-company migration is released
at user's direction for known non-Russia/non-Iran countries. Explicit historic
account stops, unresolved mergers, missing origin/country, and company-wide
hard stops remain held. Bounced/unsubscribed e-mail *address* restrictions
are never changed. No tasks, contacts or outbound objects are written.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import legacy_customer_knowledge as LUOKE

VERSION = "lanjing-country-release-v1"
MIGRATION_REASON = "需审查洛可历史联系限制（不代表澜晶已接触）"

_COUNTRY_BLOCK = re.compile(r"俄罗斯|俄联邦|\brussia\b|russian federation|россия|伊朗|\biran\b|islamic republic of iran", re.I)
_HISTORICAL_BLOCK = (
    "已合并到", "已并入", "禁止继续", "终止开发", "内部并行开发",
    "内部邮件链路测试", "不属于销售客户", "内部测试",
    "明确拒绝", "拒绝联系", "请勿联系", "不再联系", "退订", "投诉退信",
    "do not contact", "do not email", "unsubscribe", "opt-out",
)


def _archived_original(conn, legacy_id: str) -> dict | None:
    row = conn.execute("SELECT id,name,exclude_reason FROM customers WHERE id=?",
                       (legacy_id,)).fetchone()
    return dict(row) if row else None


def _knowledge_connect(path: str | Path | None):
    if path is None:
        import customer_knowledge_service as K
        return K._connect()
    c = sqlite3.connect("file:" + str(Path(path).resolve()) + "?mode=ro",uri=True)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return c


def _evaluate(conn, archive, knowledge):
    released, held = [], []
    rows = conn.execute(
        """SELECT c.id,c.name,c.country,c.status,c.excluded,c.exclude_reason,
                  c.lifecycle_state,c.lifecycle_source,c.merged_into,
                  l.legacy_customer_id,c.source_ref
           FROM customers c LEFT JOIN lanjing_history_links l
             ON l.lanjing_customer_id=c.id
           WHERE c.excluded=1 AND COALESCE(c.merged_into,'')=''
           ORDER BY c.id"""
    ).fetchall()
    for row in rows:
        x=dict(row)
        cid=x["id"]
        country=str(x.get("country") or "").strip()
        reason=None
        if x.get("exclude_reason") != MIGRATION_REASON or x.get("status")!="待人工审核":
            reason="not_migration_only"
        elif not country:
            reason="country_missing"
        elif _COUNTRY_BLOCK.search(country):
            reason="russia_iran_country"
        elif not x.get("legacy_customer_id") or x.get("source_ref")!="LUOKE:"+str(x["legacy_customer_id"]):
            reason="lineage_unverified"
        else:
            old=_archived_original(archive,x["legacy_customer_id"])
            if old is None:
                reason="original_history_missing"
            elif any(w in str(old.get("exclude_reason") or "").lower() for w in _HISTORICAL_BLOCK):
                reason="explicit_historical_stop_or_unresolved_merge"
            elif knowledge.execute(
                """SELECT 1 FROM contact_restrictions
                   WHERE customer_identity_id=?
                   AND severity='hard_block' AND channel='all' LIMIT 1""",
                ("KID:"+x["legacy_customer_id"],),
            ).fetchone():
                reason="company_wide_hard_block"
        if reason:
            held.append({"id":cid,"country":country or None,"reason":reason})
        else:
            released.append({"id":cid,"country":country,
                             "legacy_customer_id":x["legacy_customer_id"],
                             "old_status":x["status"],"old_excluded":x["excluded"],
                             "old_reason":x["exclude_reason"],
                             "old_lifecycle_state":x["lifecycle_state"],
                             "old_lifecycle_source":x["lifecycle_source"]})
    return released,held


def plan(conn, *, archive_path: str | Path | None=None,
         knowledge_path: str | Path | None=None) -> dict:
    archive_file,_=LUOKE.archive_path(archive_path)
    with LUOKE._connect_archive(archive_file) as archive:
        knowledge=_knowledge_connect(knowledge_path)
        try:
            release,held=_evaluate(conn,archive,knowledge)
        finally:
            knowledge.close()
    return {"version":VERSION,"read_only":True,"release":release,
            "held":held, "counts":{"release":len(release),"held":len(held)}}


def has_owner_release(conn, customer_id: str) -> bool:
    """Stable authorization ledger, unaffected by lifecycle worker projections."""
    try:
        return conn.execute(
            "SELECT 1 FROM lanjing_country_release_audit "
            "WHERE customer_id=? AND release_policy=? LIMIT 1",
            (customer_id,VERSION),
        ).fetchone() is not None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise


def register_new_country_authorization(conn, *, customer_id: str, country: str,
                                       legacy_customer_id: str, actor: str, now: str) -> None:
    """New explicitly selected account admitted under the owner's country rule."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS lanjing_country_release_audit(
            customer_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,legacy_customer_id TEXT NOT NULL,
            old_excluded INTEGER NOT NULL,old_exclude_reason TEXT,
            old_status TEXT,old_lifecycle_state TEXT,old_lifecycle_source TEXT,
            release_policy TEXT NOT NULL,actor TEXT NOT NULL,released_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """INSERT INTO lanjing_country_release_audit(
           customer_id,country,legacy_customer_id,old_excluded,old_exclude_reason,
           old_status,old_lifecycle_state,old_lifecycle_source,
           release_policy,actor,released_at) VALUES(?,?,?,0,NULL,'new_selection',NULL,NULL,?,?,?)""",
        (customer_id,country,legacy_customer_id,VERSION,actor,now),
    )


def new_historical_selection_needs_review(company: dict, restrictions: list[dict],
                                           *, archive_path: str | Path | None=None) -> bool:
    """Prevent reintroducing blanket company exclusions on future manual imports.

    A hard-blocked e-mail is a channel-specific restriction, NOT proof that the
    entire non-Russia/non-Iran account must be excluded. Preserve it in the
    separate immutable knowledge store. Unknown country and explicit source
    stops remain held.
    """
    from lanjing_country_only_policy import country_blocked
    country=str(company.get("country") or "").strip()
    return not country or country_blocked(country)


def apply(conn, *, archive_path: str | Path | None=None,
          knowledge_path: str | Path | None=None,
          actor: str="owner_approved_country_release") -> dict:
    from services import log_change
    conn.execute("BEGIN IMMEDIATE")
    try:
        result=plan(conn,archive_path=archive_path,knowledge_path=knowledge_path)
        now=datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lanjing_country_release_audit(
                customer_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,legacy_customer_id TEXT NOT NULL,
                old_excluded INTEGER NOT NULL,old_exclude_reason TEXT,
                old_status TEXT,old_lifecycle_state TEXT,old_lifecycle_source TEXT,
                release_policy TEXT NOT NULL,actor TEXT NOT NULL,released_at TEXT NOT NULL
            )"""
        )
        released=[]
        for item in result["release"]:
            n=conn.execute(
                """UPDATE customers
                   SET excluded=0,exclude_reason=NULL,status='待开发',
                       lifecycle_state='prospect',lifecycle_source=?,
                       lifecycle_updated_at=?,updated_at=?
                   WHERE id=? AND excluded=1 AND status='待人工审核'
                     AND exclude_reason=? AND COALESCE(merged_into,'')=''""",
                (VERSION,now,now,item["id"],MIGRATION_REASON),
            ).rowcount
            if n!=1:
                raise RuntimeError("Unexpected customer state drift: "+item["id"])
            conn.execute(
                """INSERT INTO lanjing_country_release_audit(
                   customer_id,country,legacy_customer_id,old_excluded,old_exclude_reason,
                   old_status,old_lifecycle_state,old_lifecycle_source,
                   release_policy,actor,released_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (item["id"],item["country"],item["legacy_customer_id"],
                 item["old_excluded"],item["old_reason"],item["old_status"],
                 item["old_lifecycle_state"],item["old_lifecycle_source"],
                 VERSION,actor,now),
            )
            log_change(conn,"customers",item["id"],"excluded","1","0",
                       reason="用户授权撤销非俄伊的历史迁移客户级排除；具体邮箱禁发仍有效",
                       actor=actor)
            released.append(item["id"])
        conn.commit()
        return {"ok":True,"version":VERSION,"released":released,
                "released_count":len(released),"held":result["held"],
                "no_contact_change":True,"no_outbound_change":True}
    except Exception:
        conn.rollback()
        raise
