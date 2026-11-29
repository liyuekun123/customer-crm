"""Isolated invalid-QEV, recorded mailbox-full and purpose recovery decisions.

No DSN ingestion, draft/approval/send authority or production activation.
"""
import os
from postgres_qev_gate import RecoveryEvidence, _replay_gate, READS
from postgres_runtime_pool import error_kind
from postgres_worker_preflight import missing_prerequisites
from postgres_worker_paths import private_directory
from qev_repository import QEVRepository
import lanjing_qev_contact_recovery as R
from lanjing_recipient_purpose_recovery import REASON
from temporary_delivery_policy import PAUSE_MARKER, RECOVERY_REASON


# Candidate rehearsal privileges, also used by read-only preflight.
GRANTS={t:{"SELECT":cols} for t,cols in READS.items()}
GRANTS.update({
    "contacts":{"SELECT":READS["contacts"]+",role_class,email_type"},
    "customers":{"SELECT":READS["customers"]+",owner_user_id,domain"},
    "crm_qev_verifications":{"SELECT":None,"INSERT":"email,status,next_due_at,updated_at,reason,checked_at","UPDATE":"status,next_due_at,updated_at,reason,checked_at"},
    "crm_qev_api_audit":{"SELECT":"id,email,requested_at,result,reason,status_code"},
    "crm_qev_api_evidence":{"SELECT":"audit_id,provider_verdict,technical_error,completed_at"},
    "crm_contact_recovery_jobs":{"SELECT":None,"INSERT":"customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,last_reason,next_worker_at,created_at,updated_at","UPDATE":"state,last_reason,next_worker_at,updated_at,selected_contact_id,new_email_id,candidates_checked,research_calls,research_attempts_at_start"},
    "crm_contact_recovery_events":{"SELECT":"id,recovery_id,happened_at,old_state,new_state,reason,selected_contact_id,new_email_id,actor","INSERT":"recovery_id,happened_at,old_state,new_state,reason,selected_contact_id,new_email_id,actor"},
    "crm_procurement_research":{"SELECT":"customer_id,status,attempt_count,next_due_at,updated_at","INSERT":"customer_id,version,status,attempt_count,next_due_at,created_at,updated_at","UPDATE":"version,status,next_due_at,updated_at"},
    "crm_notifications":{"SELECT":None,"INSERT":"id,kind,severity,title,body,customer_id,outbox_id,bounce_id,dedupe_key,is_read,read_at,is_resolved,resolved_at,occurrence_count,last_occurred_at,created_at,updated_at","UPDATE":"kind,severity,title,body,customer_id,outbox_id,bounce_id,is_read,read_at,is_resolved,resolved_at,occurrence_count,last_occurred_at,updated_at"},
    "tasks":{"SELECT":"customer_id,status,note"},
    "events":{"SELECT":"customer_id,direction,event_type"},
})
GRANTS["email_outbox"]["SELECT"]+=",approval_status,approved_at,scheduled_at,email_mcp_msgid,content_hash,contact_id,created_at"
GRANTS["email_bounces"]["SELECT"]+=",status_code,diagnostic"


def reconcile_invalid(pool, *, configured_path, limit=20, seed=True):
    return _reconcile(pool,configured_path=configured_path,limit=limit,seed=seed,include_temporary=False)


def reconcile_recorded(pool, *, configured_path, limit=20, seed=True):
    """Also advance already-recorded mailbox-full jobs; no DSN ingestion authority."""
    return _reconcile(pool,configured_path=configured_path,limit=limit,seed=seed,include_temporary=True)


def reconcile_purpose(pool, *, configured_path, limit=20):
    """Advance already-recorded purpose jobs using the original decision path."""
    return _reconcile(pool,configured_path=configured_path,limit=limit,seed=False,include_temporary=False,purpose_only=True)


def _reconcile(pool, *, configured_path, limit, seed, include_temporary,purpose_only=False):
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise PermissionError("Isolated recovery only")
    root=private_directory(configured_path,allow_missing_leaf=True)
    if purpose_only:
        from postgres_recipient_purpose_worker import PurposeWorkerPort
    with pool.transaction(read_only=True) as c:
        if purpose_only:PurposeWorkerPort(c)
        else:RecoveryEvidence(c)
        if missing_prerequisites(c,"qev_purpose_worker" if purpose_only else "qev_recovery"):
            raise PermissionError("Missing isolated QEV recovery privileges")
    with pool.transaction() as c:
        purpose_port=PurposeWorkerPort(c) if purpose_only else None
        evidence=purpose_port.identity if purpose_port else RecoveryEvidence(c)
        repo=QEVRepository(c,dialect="postgresql")
        repo.admission_lock()
        created=R.backfill_invalid(c,repository=repo)["created"] if seed else 0
        rows=repo.recovery_due(R.nowstr(),max(1,min(int(limit),100)),
            only_reason=REASON if purpose_only else None,
            exclude_reasons=() if purpose_only else (REASON,) if include_temporary else (REASON,RECOVERY_REASON))
        results=[]
        for row in rows:
            job=dict(row)
            try:
                # Savepoint: a known row-local failure cannot retain a partial
                # transition, event, research request or verification queue.
                with c.transaction():
                    result=R._advance_one(c,job,repo=repo,evidence=evidence,
                        admit=lambda email,cid,contact:_replay_gate(c,email,cid,contact,repo=repo,evidence=evidence,root=root),
                        paused=lambda cid:bool(repo.query("recovery_pause",cid,PAUSE_MARKER+"%").fetchone()),
                        queue=lambda j:R._queue_research_record(c,j,repository=repo),purpose_repository=purpose_port)
            except Exception as exc:
                # Do not retry permission/connection/transaction/unknown
                # outcomes, or a competing state claim. Fail the batch closed.
                if error_kind(exc)!="constraint" and not isinstance(exc,ValueError):
                    raise
                reason="worker_"+type(exc).__name__
                result=R._transition(c,job,"retry_wait",reason,next_due=R.later(60),repository=repo)
            results.append({"customer_id":job["customer_id"],"state":result["state"],"job_id":job["id"]})
    return {"created":created,"processed":len(results),"items":results,"sent":False,"approved":False,"ai_called":False,"qev_called":False}
