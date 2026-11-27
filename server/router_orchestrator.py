from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import audit_contract_service as AUDIT
import idempotency_contract_service as IDEMPOTENCY
import automation_operational_health_service as OP_HEALTH
import worker_orchestrator_service as ORC
import orchestrator_supervisor as SUPERVISOR


router = APIRouter(prefix="/api/orchestrator", tags=["orchestrator"])


class OrchestratorRunIn(BaseModel):
    limit: int = 5
    mode: str = "preview"


@router.get("/status")
def orchestrator_status():
    return ORC.status()


@router.get("/supervisor-status")
def orchestrator_supervisor_status():
    return SUPERVISOR.status()


@router.get("/preview")
def orchestrator_preview(limit: int = 5):
    return ORC.preview(limit=limit)

@router.get("/audit-contract")
def orchestrator_audit_contract(recent_limit: int = 500):
    return AUDIT.snapshot(recent_limit=recent_limit)

@router.get("/idempotency-contract")
def orchestrator_idempotency_contract():
    return IDEMPOTENCY.snapshot()


@router.get("/operational-health")
def orchestrator_operational_health(hours: int = 24):
    return OP_HEALTH.snapshot(hours=hours, runtime=ORC.status())


@router.get("/runs")
def orchestrator_runs(limit: int = 20, include_details: bool = True):
    try:
        return ORC.recent_runs(limit=limit, include_details=include_details)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/run-once")
def orchestrator_run_once(payload: OrchestratorRunIn):
    mode = str(payload.mode or "preview").strip().lower()
    if mode == "preview":
        return ORC.preview(limit=payload.limit)
    if mode != "execute":
        raise HTTPException(status_code=400, detail="mode must be preview or execute")
    try:
        return ORC.run_once(limit=payload.limit, requested_by="web")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
