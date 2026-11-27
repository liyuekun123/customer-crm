"""Owner-confirmed, non-destructive duplicate account consolidation.

Unlike the old /duplicates/merge code, this does not DELETE or reparent any
contact, event, quote, outbox, Provider audit, or historical customer record.
The alias remains a read-only source; merged_into suppresses duplicate
autonomous outreach. Exact pairs are confirmed by the owner separately.
"""
from __future__ import annotations

from db import now_str
from services import log_change
import lanjing_open_customer_guard as OPEN_GUARD

VERSION = "safe-customer-consolidation-v1"
_TASK_CANCELLATION = "merged_into_canonical"


class UnsafeConsolidation(ValueError):
    pass


def _count(conn, table, customer_id):
    return int(conn.execute(
        f"SELECT COUNT(*) FROM {table} WHERE customer_id=?",
        (customer_id,),
    ).fetchone()[0])


def linked_sources(conn, canonical_id, owner_user_id):
    """Read-only owner-scoped source records for the canonical customer UI."""
    if not owner_user_id:
        return []
    return [dict(row) for row in conn.execute(
        """SELECT a.id,a.name,a.country,a.domain,a.source_primary,a.source_ref,
                  a.exclude_reason,
                  (SELECT COUNT(*) FROM contacts k WHERE k.customer_id=a.id)
                    AS contacts_count,
                  (SELECT COUNT(*) FROM events e WHERE e.customer_id=a.id)
                    AS events_count,
                  (SELECT COUNT(*) FROM email_outbox m WHERE m.customer_id=a.id)
                    AS emails_count
           FROM customers a
           WHERE a.merged_into=? AND a.owner_user_id=?
           ORDER BY a.id LIMIT 25""",
        (canonical_id, owner_user_id),
    )]


def preview(conn, pairs):
    """Verify exact same-domain, same-owner aliases without any SQL writes."""
    if not pairs or len(pairs) > 10 or len(set(pairs)) != len(pairs):
        raise UnsafeConsolidation("Expected 1..10 distinct explicitly chosen pairs")
    touched = [cid for pair in pairs for cid in pair]
    if len(set(touched)) != len(touched):
        raise UnsafeConsolidation("A customer cannot appear in two pairs")
    result = []
    for keep_id, alias_id in pairs:
        if not keep_id or keep_id == alias_id:
            raise UnsafeConsolidation("Invalid account identifiers")
        keep = conn.execute(
            "SELECT * FROM customers WHERE id=?", (keep_id,)
        ).fetchone()
        alias = conn.execute(
            "SELECT * FROM customers WHERE id=?", (alias_id,)
        ).fetchone()
        if not keep or not alias:
            raise UnsafeConsolidation("Unknown account")
        keep, alias = dict(keep), dict(alias)
        if keep["merged_into"] or keep["excluded"]:
            raise UnsafeConsolidation(f"Canonical account not active: {keep_id}")
        if alias["merged_into"] or alias["excluded"]:
            raise UnsafeConsolidation(f"Alias is already merged/excluded: {alias_id}")
        domain_a = str(keep.get("domain") or "").strip().lower()
        domain_b = str(alias.get("domain") or "").strip().lower()
        if not domain_a or domain_a != domain_b:
            raise UnsafeConsolidation(f"Official domain mismatch: {alias_id}")
        if (not keep.get("owner_user_id")
            or keep["owner_user_id"] != alias.get("owner_user_id")):
            raise UnsafeConsolidation(f"Cross-employee ownership: {alias_id}")
        if (keep.get("country") and alias.get("country")
            and keep["country"].strip() != alias["country"].strip()):
            raise UnsafeConsolidation(f"Different countries: {alias_id}")
        if conn.execute(
            "SELECT 1 FROM customers WHERE merged_into=? LIMIT 1",
            (alias_id,),
        ).fetchone():
            raise UnsafeConsolidation(f"Alias already has dependent aliases: {alias_id}")
        for table in ("events", "quotes", "email_outbox", "whatsapp_outbox"):
            if _count(conn, table, alias_id):
                raise UnsafeConsolidation(
                    f"Alias contains business correspondence in {table}: {alias_id}"
                )
        open_tasks = [dict(row) for row in conn.execute(
            """SELECT id,task_type,kind,is_send,status,processing_state
               FROM tasks WHERE customer_id=? AND status='open'""",
            (alias_id,),
        )]
        if any(int(t["is_send"] or 0) for t in open_tasks):
            raise UnsafeConsolidation(
                f"Alias has live send tasks: {alias_id}"
            )
        result.append({
            "keep": keep_id, "alias": alias_id, "domain": domain_a,
            "owner_user_id": keep["owner_user_id"],
            "alias_name": alias["name"],
            "contacts_preserved": _count(conn, "contacts", alias_id),
            "tasks_to_cancel": [t["id"] for t in open_tasks],
            "alias_before": {
                key: alias.get(key) for key in (
                    "excluded", "exclude_reason", "merged_into",
                    "lifecycle_state", "lifecycle_source",
                    "lifecycle_updated_at", "updated_at",
                )
            },
        })
    return result


def consolidate(conn, pairs, *, confirmed=False, actor="owner_manual", reason=""):
    """Atomically link confirmed aliases and stop only their unsent tasks."""
    if not confirmed or actor != "owner_manual" or not str(reason).strip():
        raise PermissionError("Explicit human owner confirmation is required")
    if conn.in_transaction:
        raise RuntimeError("Start outside an existing SQL transaction")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            """SELECT 1 FROM worker_orchestrator_runs
               WHERE status IN ('running','started','pending') LIMIT 1"""
        ).fetchone():
            raise UnsafeConsolidation("Orchestrator is active; retry when idle")
        if conn.execute(
            """SELECT 1 FROM email_outbox
               WHERE status IN ('sending','dispatching','processing') LIMIT 1"""
        ).fetchone():
            raise UnsafeConsolidation("Email handoff is active; retry when idle")
        items = preview(conn, pairs)
        now = now_str()
        for item in items:
            cid, keep_id = item["alias"], item["keep"]
            old = item["alias_before"]
            approval_id = OPEN_GUARD.approve_human(
                conn, cid, "merge", actor=actor, reason=reason
            )
            after = {
                "merged_into": keep_id,
                "excluded": 1,
                "exclude_reason": f"同官网重复档已关联澜晶主客户 {keep_id}；保留原始资料",
                "lifecycle_state": "stopped",
                "lifecycle_source": VERSION,
                "lifecycle_updated_at": now,
                "updated_at": now,
            }
            changed = conn.execute(
                """UPDATE customers SET merged_into=?,excluded=?,
                   exclude_reason=?,lifecycle_state=?,lifecycle_source=?,
                   lifecycle_updated_at=?,updated_at=?
                   WHERE id=? AND excluded=0 AND merged_into IS NULL
                     AND owner_user_id=? AND lower(trim(domain))=?""",
                (
                    *after.values(), cid, item["owner_user_id"], item["domain"],
                ),
            ).rowcount
            if changed != 1:
                raise UnsafeConsolidation(f"Concurrent account change: {cid}")
            for field, value in after.items():
                log_change(
                    conn, "customers", cid, field, old.get(field), value,
                    reason=reason, actor=actor,
                    evidence={
                        "version": VERSION, "canonical_customer_id": keep_id,
                        "alias_customer_id": cid, "non_destructive": True,
                    },
                )
            for task_id in item["tasks_to_cancel"]:
                changed = conn.execute(
                    """UPDATE tasks SET status='cancelled',
                       processing_state=?,updated_at=?
                       WHERE id=? AND customer_id=? AND status='open'
                         AND COALESCE(is_send,0)=0""",
                    (_TASK_CANCELLATION, now, task_id, cid),
                ).rowcount
                if changed != 1:
                    raise UnsafeConsolidation(f"Concurrent task change: {task_id}")
                log_change(
                    conn, "tasks", task_id, "status", "open", "cancelled",
                    reason=f"重复客户归并至 {keep_id}；原待办保留，不再独立研究/开发",
                    actor=actor,
                    evidence={"version": VERSION, "canonical_customer_id": keep_id},
                )
            OPEN_GUARD.consume(conn, approval_id)
        conn.commit()
        return {"ok": True, "version": VERSION, "linked": items,
                "contacts_deleted": 0, "events_deleted": 0,
                "email_outbox_modified": 0, "sent": False}
    except Exception:
        conn.rollback()
        raise
