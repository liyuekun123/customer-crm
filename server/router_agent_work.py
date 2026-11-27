from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

import agent_work_service as AWS
import agent_work_sync as AWSYNC
import agent_work_watchdog as AWATCH

router = APIRouter(prefix="/api/agent-work", tags=["agent-work"])


class AgentWorkRunIn(BaseModel):
    limit: int = 5


@router.get("/queue")
def get_agent_work_queue(limit: int = 100, compact: int = 0):
    out = AWS.queue_snapshot(limit=limit)
    if compact:
        # Today only renders a few automatic/human rows and aggregate review counts.
        # The 100-row review_backlog was ~130 KB by itself and was never rendered there.
        out["human"] = (out.get("human") or [])[:12]
        out["review_backlog"] = []
        out["compact"] = True
    return out


@router.get("/status")
def get_agent_work_status():
    out = AWATCH.effective_worker_status()
    out["watchdog"] = AWATCH.status()
    return out


@router.post("/watchdog/check")
def run_agent_work_watchdog():
    return AWATCH.check_once()


@router.post("/process")
def process_agent_work(payload: AgentWorkRunIn):
    return AWS.process_batch(payload.limit)
