from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import task_work_service as TWS
import task_rule_policy as TRP
import task_rule_migration as TRM
import task_work_sync as TWSYNC
import task_gate_service as TGS
import task_gate_recovery_source_service as TGRS
import task_gate_recovery_service as TGR
import task_gate_failure_service as TGF
import cadence_revoked_monitor as REVOKED_MONITOR
import lanjing_outreach_funnel_service as OUTREACH_FUNNEL
from db import get_conn


router = APIRouter(prefix="/api/task-work", tags=["task-work"])


class TaskWorkRunIn(BaseModel):
    limit: int = 10
    mode: str = "shadow"


class GateRecoveryRunIn(BaseModel):
    limit: int = 5
    mode: str = "shadow"


class GateRecoveryReactivateIn(BaseModel):
    task_id: str
    evidence_kind: str | None = None
    evidence_ref: str | None = None


@router.get("/status")
def get_task_work_status(request: Request = None):
    queue = TWS.queue_snapshot(limit=0)
    import multi_sales_push_scope as PUSH_SCOPE
    owner = None
    if PUSH_SCOPE.multi_mode():
        who=getattr(getattr(request,"state",None),"crm_user_id",None)
        role=getattr(getattr(request,"state",None),"crm_user_role",None)
        if not who or not role:
            raise HTTPException(401,"Verified employee identity required")
        if role != "admin":
            owner=who
    conn=get_conn()
    try:
        revoked=REVOKED_MONITOR.snapshot(conn,owner_user_id=owner,limit=500)
    finally:
        conn.close()
    return {
        **TWS.service_status(),
        "runtime": TWSYNC.status(),
        "queue_counts": queue["counts"],
        "total_open": queue["total_open"],
        "revoked_followup_health": {
            "checked":revoked["checked"],
            "counts":revoked["counts"],
            "needs_attention":revoked["needs_attention"],
            "read_only":True,
        },
    }



@router.get("/overview")
def get_task_work_overview(limit: int = 8):
    out = TWS.task_work_overview(limit=limit)
    out["worker"] = {
        **TWS.service_status(),
        "runtime": TWSYNC.status(),
    }
    return out


@router.get("/outreach-funnel")
def get_outreach_funnel(request: Request, day: str | None = None):
    """Admin-facing read-only business yield, separate from Worker liveness."""
    import multi_sales_push_scope as PUSH_SCOPE
    if PUSH_SCOPE.multi_mode():
        if not getattr(request.state, "crm_user_id", None):
            raise HTTPException(401, "Verified employee identity required")
        if getattr(request.state, "crm_user_role", None) != "admin":
            raise HTTPException(403, "Aggregate customer funnel requires admin")
    conn = get_conn()
    try:
        try:
            return OUTREACH_FUNNEL.snapshot(conn, cohort_day=day)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    finally:
        conn.close()


@router.get("/queue")
def get_task_work_queue(limit: int = 100):
    return TWS.queue_snapshot(limit=limit)


@router.get("/classification-audit")
def get_task_classification_audit(limit: int = 200):
    return TWS.classification_audit_snapshot(limit=limit)


@router.get("/policy-contract")
def get_task_rule_policy_contract():
    return TRP.contract_snapshot()


@router.get("/migration-plan")
def get_task_rule_migration_plan(limit: int = 500):
    return TRM.migration_snapshot(limit=limit)


@router.get("/gate-contract")
def get_task_gate_contract():
    return TGS.contract()


@router.get("/gates")
def get_task_gates(status: str | None = None, gate_type: str | None = None, limit: int = 200):
    conn = get_conn()
    try:
        try:
            items = TGS.list_gates(conn, status=status, gate_type=gate_type, limit=limit)
        except TGS.GateError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "items": items, "count": len(items)}
    finally:
        conn.close()


@router.get("/gate-backfill-plan")
def get_task_gate_backfill_plan(limit: int = 1000):
    return TGS.backfill_preview(limit=limit)


@router.get("/gate-recovery-queue")
def get_task_gate_recovery_queue(limit: int = 500):
    """Read-only P4.2 schedule preview; never performs recovery or advances attempts."""
    return TGS.recovery_queue_preview(limit=limit)


@router.get("/gate-recovery-source-contract")
def get_task_gate_recovery_source_contract():
    return TGRS.contract()


@router.get("/gate-recovery-plans")
def get_task_gate_recovery_plans(
    due_only: bool = False, gate_type: str | None = None, limit: int = 200
):
    try:
        return TGRS.preview(due_only=due_only, gate_type=gate_type, limit=limit)
    except TGS.GateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/gate-recovery-status")
def get_task_gate_recovery_status():
    return TGR.status()


@router.post("/gate-recovery-process")
def process_task_gate_recovery(payload: GateRecoveryRunIn):
    try:
        return TGR.process_batch(payload.limit, mode=payload.mode)
    except (ValueError, TGS.GateError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/gate-recovery-finalization-plan")
def get_task_gate_recovery_finalization_plan(limit: int = 200):
    return TGF.preview(limit=limit)


@router.post("/gate-recovery-finalize")
def finalize_task_gate_recovery(payload: GateRecoveryRunIn):
    try:
        return TGF.process_batch(payload.limit, mode=payload.mode)
    except (ValueError, TGS.GateError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/gate-recovery-reactivate")
def reactivate_task_gate_recovery(payload: GateRecoveryReactivateIn):
    conn = get_conn()
    try:
        try:
            out = TGF.reactivate_if_new_evidence(
                conn,
                payload.task_id,
                actor="web",
                external_evidence=(
                    {
                        "kind": payload.evidence_kind,
                        "ref": payload.evidence_ref,
                    }
                    if payload.evidence_kind else None
                ),
            )
            conn.commit()
            return out
        except TGS.GateError as exc:
            conn.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


@router.get("/duplicates")
def get_task_work_duplicates(limit: int = 100):
    return TWS.duplicate_task_snapshot(limit=limit)


@router.get("/fulfilled")
def get_task_work_fulfilled(limit: int = 100):
    return TWS.fulfilled_task_snapshot(limit=limit)


@router.post("/process")
def process_task_work(payload: TaskWorkRunIn):
    try:
        return TWS.process_batch(payload.limit, mode=payload.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
