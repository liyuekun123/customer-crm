"""Background, bounded AI replacement-contact research for authenticated bounces.

This worker NEVER sends, schedules, or approves email. No retry of SMTP is
performed here. A durable attempt is claimed before expensive provider work.
"""
from __future__ import annotations

import os
import threading
from db import get_conn, now_str
import email_bounce_contact_recovery as REC
import crm_runtime_control as CONTROL
import company_runtime_scope as SCOPE

_ENABLED = os.environ.get("EMAIL_BOUNCE_RECOVERY_ENABLED", "1").lower() not in {"0", "false", "off"}
_INTERVAL = max(60, int(os.environ.get("EMAIL_BOUNCE_RECOVERY_INTERVAL", "120")))
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()


def sync_once(*, research_fn=None, provider_fn=None) -> dict:
    if SCOPE.active_company() != "LANJING" or not CONTROL.automation_enabled():
        return {"ok": True, "status": "paused", "processed": 0}
    if not _lock.acquire(blocking=False):
        return {"ok": True, "status": "already_running", "processed": 0}
    try:
        conn = get_conn()
        try:
            created = REC.seed(conn)
            # Treat any worker abruptly stopped in an expensive Provider call as
            # a consumed attempt. Allow only the remaining budget to retry.
            import datetime
            stale_before = (
                datetime.datetime.now() - datetime.timedelta(hours=6)
            ).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """UPDATE email_bounce_contact_recovery
                   SET state=CASE WHEN attempts>=? THEN 'exhausted' ELSE 'retry_due' END,
                       next_attempt_at=CASE WHEN attempts>=? THEN NULL ELSE ? END,
                       last_error='previous_research_interrupted',updated_at=?
                   WHERE state='researching' AND last_attempt_at<?""",
                (REC.MAX_ATTEMPTS, REC.MAX_ATTEMPTS, now_str(), now_str(), stale_before),
            )
            # An interrupted draft Provider call has uncertain outcome.
            # Never silently call it again or authorize sending.
            conn.execute(
                """UPDATE email_bounce_contact_recovery
                   SET state='draft_preparation_failed',next_attempt_at=NULL,
                       last_error='prior_draft_provider_outcome_unknown',updated_at=?
                   WHERE state='draft_preparing' AND updated_at<?""",
                (now_str(),stale_before),
            )
            # A separate evidence-only workflow: expired budgets are NOT
            # requeued for AI/search. Existing official/historical contacts
            # are reassessed as CRM evidence changes, with a recorded state
            # transition and no new outbound items.
            evidence_review = REC.reconcile_exhausted_evidence(conn, limit=30)
            delivery_sync = REC.reconcile_replacement_delivery(conn, limit=30)
            completion = REC.finalize_exhausted_recoveries(conn, limit=15)
            conn.commit()
            # Provider was interrupted after claim? Do not repeat indefinitely.
            # Exhausted claims are left for human review; only a distinct future
            # bounce event may be separately assessed under the customer cap.
            if conn.execute(
                """SELECT 1 FROM email_bounce_contact_recovery
                   WHERE state='provider_paused'
                     AND last_error LIKE 'provider_quota:%' LIMIT 1"""
            ).fetchone():
                return {"ok": True, "status": "provider_quota_pause",
                        "processed": 0, "seeded": created["created"],
                        "evidence_review": evidence_review,
                        "delivery_sync": delivery_sync}
            queued_draft = conn.execute(
                """SELECT * FROM email_bounce_contact_recovery
                   WHERE state='draft_preparation_queued'
                     AND next_attempt_at<=?
                   ORDER BY next_attempt_at,id LIMIT 1""",
                (now_str(),),
            ).fetchone()
            if queued_draft and not REC.AIP.quota_wait_state("generate_initial_outreach_v1"):
                result = REC.prepare_queued_review_draft(conn, dict(queued_draft))
                conn.commit()
                return {"ok": True, "processed": int(result.get("state")!="provider_quota_wait"),
                        "operation": "stored_evidence_draft",
                        "result": result, "evidence_review": evidence_review,
                        "delivery_sync": delivery_sync}
            due = conn.execute(
                """SELECT * FROM email_bounce_contact_recovery
                   WHERE state IN ('queued','retry_due')
                     AND next_attempt_at<=?
                   ORDER BY next_attempt_at,id LIMIT 1""",
                (now_str(),),
            ).fetchone()
            if not due:
                return {"ok": True, "status": "idle", "processed": 0,
                        "seeded": created["created"], "evidence_review": evidence_review,
                        "delivery_sync": delivery_sync}
            result = REC.work_once(
                conn, dict(due), research_fn=research_fn, provider_fn=provider_fn
            )
            conn.commit()
            return {"ok": True, "processed": int(result.get("state")!="provider_quota_wait"), "seeded": created["created"],
                    "result": result, "evidence_review": evidence_review,
                    "delivery_sync": delivery_sync}
        finally:
            conn.close()
    finally:
        _lock.release()


def _loop():
    import release_drain as DRAIN
    while not _stop.is_set():
        try:
            DRAIN.run("crm",sync_once)
        except Exception as exc:
            print("[email-bounce-contact-recovery]", str(exc)[:500])
        if _stop.wait(_INTERVAL):
            break


def start():
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-bounce-contact-recovery", daemon=True)
    _thread.start()


def stop():
    _stop.set()


def status():
    return {"enabled": _ENABLED, "running": bool(_thread and _thread.is_alive()),
            "interval_seconds": _INTERVAL, "max_research_attempts": REC.MAX_ATTEMPTS}
