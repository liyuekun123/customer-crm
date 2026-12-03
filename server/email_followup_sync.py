"""Optional phase-9 due-task generator. Disabled by default."""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from db import get_conn, now_str
import email_ai_provider as AIP
import crm_runtime_control as RUNTIME_CONTROL
import email_followup_service as EFS
import services as SV


_ENABLED = os.environ.get("EMAIL_FOLLOWUP_SYNC_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
_INTERVAL = max(60.0, float(os.environ.get("EMAIL_FOLLOWUP_SYNC_INTERVAL", "300")))
_LIMIT = max(1, min(int(os.environ.get("EMAIL_FOLLOWUP_SYNC_LIMIT", "20")), 100))
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()


def _decode_rows(rows):
    out = []
    for raw in rows:
        d = dict(raw)
        for key in ("focus_products_json", "unsupported_products_json", "risk_flags_json"):
            try:
                d[key[:-5]] = json.loads(d.get(key) or "[]")
            except Exception:
                d[key[:-5]] = []
        out.append(d)
    return out


def due_candidates(conn, limit: int = 100, *,
                   owner_user_id: str | None = None) -> list[dict[str, Any]]:
    from database_access import sql_for
    now = now_str()
    scope = sql_for(
        conn,
        sqlite=" AND c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)",
        pg=" AND c.owner_user_id=%s AND (t.assigned_user_id IS NULL OR t.assigned_user_id=%s)",
    ) if owner_user_id else ""
    args = ((owner_user_id,owner_user_id) if owner_user_id else ())
    import dispatch_dependency_state as DEP
    cap=max(1,min(int(limit),300))
    sql = sql_for(
        conn,
        sqlite="""SELECT t.id task_id,t.customer_id,t.action,t.due_date,t.kind,t.priority,t.note,t.is_send,
                  c.name customer_name,c.country,c.status customer_status,
                  g.status generation_status,g.block_reason,g.outbox_id
           FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           LEFT JOIN email_followup_generation g ON g.task_id=t.id
           WHERE t.status='open' AND t.is_send=1
             AND t.kind IN ('action','follow_up')
             AND length(COALESCE(t.due_date,''))>=16
             AND (substr(t.due_date,12,5)<>'00:00'
               OR (t.task_type='no_reply_followup'
                 AND t.trigger_type='no_reply_at'
                 AND substr(COALESCE(t.trigger_at,''),1,16)=substr(t.due_date,1,16)
                 AND instr(COALESCE(t.note,''),
                      '【系统节奏任务 customer-cadence-v2】')>0))
             AND t.due_date<=?
             AND COALESCE(t.processing_state,'idle') NOT IN ('needs_human','loop_frozen','claimed','awaiting_approval')
             AND (t.next_worker_at IS NULL OR t.next_worker_at='' OR t.next_worker_at<=?)
             AND NOT EXISTS(SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id AND eo.customer_id=t.customer_id
                AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','missed')
                AND eo.approval_status IN ('awaiting_approval','approved'))
             AND COALESCE(g.status,'')<>'needs_review'
             AND NOT (COALESCE(g.status,'')='failed'
               AND CASE WHEN json_valid(g.provider_payload_json)
                   THEN json_extract(g.provider_payload_json,'$._followup_copy_repair') IS NOT NULL
                   ELSE 0 END)
           """+scope+""" ORDER BY t.due_date,t.id LIMIT ?""",
        pg="""SELECT t.id task_id,t.customer_id,t.action,t.due_date,t.kind,t.priority,t.note,t.is_send,
                  c.name customer_name,c.country,c.status customer_status,
                  g.status generation_status,g.block_reason,g.outbox_id
           FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           LEFT JOIN email_followup_generation g ON g.task_id=t.id
           WHERE t.status='open' AND t.is_send=1
             AND t.kind IN ('action','follow_up')
             AND length(COALESCE(t.due_date,''))>=16
             AND (substr(t.due_date,12,5)<>'00:00'
               OR (t.task_type='no_reply_followup'
                 AND t.trigger_type='no_reply_at'
                 AND substr(COALESCE(t.trigger_at,''),1,16)=substr(t.due_date,1,16)
                 AND pg_catalog.strpos(COALESCE(t.note,''),
                      '【系统节奏任务 customer-cadence-v2】')>0))
             AND t.due_date<=%s
             AND COALESCE(t.processing_state,'idle') NOT IN ('needs_human','loop_frozen','claimed','awaiting_approval')
             AND (t.next_worker_at IS NULL OR t.next_worker_at='' OR t.next_worker_at<=%s)
             AND NOT EXISTS(SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id AND eo.customer_id=t.customer_id
                AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','missed')
                AND eo.approval_status IN ('awaiting_approval','approved'))
             AND COALESCE(g.status,'')<>'needs_review'
             AND NOT (COALESCE(g.status,'')='failed'
               AND CASE WHEN pg_input_is_valid(g.provider_payload_json,'jsonb')
                   THEN (g.provider_payload_json::jsonb->'_followup_copy_repair') IS NOT NULL
                        AND jsonb_typeof(g.provider_payload_json::jsonb->'_followup_copy_repair')<>'null'
                   ELSE false END)
           """+scope+""" ORDER BY t.due_date,t.id LIMIT %s""",
    )
    candidates=[
        dict(r) for r in conn.execute(sql,(now,now,*args,300))
    ]
    ready=[x for x in candidates if not DEP.followup_wait(conn,x)]
    # Daily outreach planner: value/market/urgency order when mode=on,
    # unchanged FIFO otherwise. Ordering only; every gate still applies.
    import daily_outreach_planner as PLANNER
    return PLANNER.reorder(conn,ready)[:cap]


def generate_due(*, limit: int | None = None,
                 owner_user_id: str | None = None,
                 conn_factory=None) -> dict[str, Any]:
    import dispatch_dependency_state as DEP
    connect=conn_factory or get_conn
    repair=connect()
    try:
        # Owner-scoped/manual endpoints must not mutate other employee tasks.
        repaired=DEP.reconcile_tasks(repair) if owner_user_id is None else {}
        repair.commit()
    finally:repair.close()
    provider = AIP.provider_status()
    if not provider.get("enabled", True) or AIP.quota_wait_state("generate_customer_followup_v1"):
        return {
            "ok": True, "paused": True, "skipped": "provider_quota_wait" if AIP.quota_wait_state("generate_customer_followup_v1") else "provider_paused",
            "provider": provider, "checked": 0, "generated": 0,
            "needs_review": 0, "blocked": 0, "failed": 0, "drafts_created": 0,
            "errors": [], "at": now_str(),
        }
    if not provider.get("configured"):
        return {"ok": False, "error": "AI provider is not configured", "provider": provider}
    connect=conn_factory or get_conn
    with _lock:
        conn = connect()
        try:
            candidates = due_candidates(
                conn, limit or _LIMIT,owner_user_id=owner_user_id)
        finally:
            conn.close()
        summary = {
            "ok": True, "provider": provider, "checked": 0, "generated": 0,
            "needs_review": 0, "blocked": 0, "failed": 0, "drafts_created": 0,
            "errors": [], "at": now_str(),
        }
        import release_drain as DRAIN
        for item in candidates:
            if DRAIN.holding("crm"):
                summary['skipped']='release_drain';break
            if AIP.quota_wait_state("generate_customer_followup_v1"):
                summary['skipped']='provider_quota_wait';break
            conn = connect()
            try:
                live_state = conn.execute(
                    "SELECT COALESCE(processing_state,'idle') FROM tasks WHERE id=?",
                    (item["task_id"],),
                ).fetchone()
                if (live_state and live_state[0] in ("claimed", "needs_human", "loop_frozen", "awaiting_approval")) or DEP.active_task_email(conn,item["task_id"],item["customer_id"]) or DEP.followup_wait(conn,item):
                    continue
                summary["checked"] += 1
                run_id = f"email-followup-sync:{item['task_id']}:{now_str()}"
                with SV.audit_scope(
                    run_id=run_id,
                    evidence={
                        "worker": "email_followup_sync",
                        "task_id": item["task_id"],
                        "customer_id": item.get("customer_id"),
                    },
                ):
                    kwargs={"create_draft":True}
                    if owner_user_id:
                        kwargs["expected_owner_user_id"]=owner_user_id
                    result = EFS.generate_for_task(conn, item["task_id"], **kwargs)
                conn.commit()
                if result.get("block_reason") == "generation_in_flight":
                    continue
                status = result.get("status")
                if status in summary:
                    summary[status] += 1
                if result.get("created_draft"):
                    summary["drafts_created"] += 1
            except AIP.ProviderQuotaError:
                conn.rollback();summary['skipped']='provider_quota_wait';break
            except Exception as e:
                conn.commit()
                summary["failed"] += 1
                summary["errors"].append({"task_id": item["task_id"], "error": str(e)})
            finally:
                conn.close()
        return summary


def status(*, recent_limit: int = 50) -> dict[str, Any]:
    conn = get_conn()
    try:
        counts = {
            r["status"]: r["n"]
            for r in conn.execute(
                "SELECT status,COUNT(*) n FROM email_followup_generation GROUP BY status"
            )
        }
        candidates = due_candidates(conn, 100)
        recent = _decode_rows(conn.execute(
            """SELECT g.*,t.action,t.due_date,t.status task_status,t.is_send,
                      c.name customer_name,ct.name contact_name,ct.email contact_email
               FROM email_followup_generation g
               JOIN tasks t ON t.id=g.task_id
               JOIN customers c ON c.id=g.customer_id
               LEFT JOIN contacts ct ON ct.id=g.contact_id
               ORDER BY COALESCE(g.generated_at,g.updated_at) DESC,g.id DESC LIMIT ?""",
            (max(1, min(int(recent_limit), 100)),),
        ))
        return {
            "ok": True, "enabled": _ENABLED, "interval_seconds": _INTERVAL,
            "limit": _LIMIT, "provider": AIP.provider_status(),
            "counts": counts, "candidates": candidates, "recent": recent,
        }
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        if not RUNTIME_CONTROL.automation_enabled():
            continue
        try:
            DRAIN.run("crm",generate_due)
        except Exception as e:
            print("[email-followup-sync]", e)


def start() -> None:
    global _thread
    if not _ENABLED or not AIP.provider_status().get("configured"):
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-email-followup-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
