"""Read/summary APIs for Daily Acquisition DA-01/DA-02."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from db import get_conn
import daily_acquisition_service as DAS
import prospect_inventory_v3 as INV
import worker_orchestrator_service as ORC
import prospect_weekend_acquisition as WEEKEND
import prospect_quality_conversion as QUALITY_CONVERSION
import qg02_commercial_value as QG02
import qg03_development_readiness as QG03
import qg04_source_yield as QG04
import qg05_outcome_feedback as QG05
import qg06_novelty_conversion as QG06
import qg07_commercial_review as QG07
import qg07_ai_review as QG07AI
import qg08_ai_followup as QG08
import qg09_independent_evidence as QG09
import qg10_source_verification as QG10
import qg11_buyer_supply as QG11
import qg12_candidate_conversion as QG12
import qg13_held_evidence as QG13
import agent_work_service as AGENT_WORK
import acquisition_business_workbench as BUSINESS_WORKBENCH

router = APIRouter(prefix="/api/daily-acquisition", tags=["daily-acquisition"])


class QG07HumanReviewIn(BaseModel):
    decision: str
    review_hash: str
    note: str


class ResearchOnlyCommercialReleaseIn(BaseModel):
    note: str


def _runtime():
    return ORC.status()


@router.get("/status")
def daily_acquisition_status():
    conn = get_conn()
    try:
        return DAS.preview(conn, runtime=_runtime())
    finally:
        conn.close()


@router.get("/inventory-v3")
def daily_acquisition_inventory_v3(limit: int=100):
    conn=get_conn()
    try:
        return INV.report(conn,limit=limit)
    finally:
        conn.close()


@router.get("/today-results")
def daily_acquisition_today_results():
    """Alex's original dashboard: stored results, not live analysis."""
    import multi_sales_shared_prospect_pipeline_m720 as PIPE
    conn = get_conn()
    try:
        return PIPE.today_results(conn, "usr_alex")
    finally:
        conn.close()


@router.get("/workbench")
def daily_acquisition_business_workbench(compact: int=0):
    """Customer-development results and next actions; read-only."""
    conn=get_conn()
    try:
        return BUSINESS_WORKBENCH.report(conn,compact=bool(compact))
    finally:
        conn.close()


@router.get("/source-effectiveness")
def daily_acquisition_source_effectiveness():
    """Read-only source and search-intent yield comparison."""
    conn = get_conn()
    try:
        return WEEKEND.report(conn)
    finally:
        conn.close()


@router.get("/quality-conversion")
def daily_acquisition_quality_conversion():
    """Read-only official evidence and contact conversion diagnostics."""
    conn = get_conn()
    try:
        return QUALITY_CONVERSION.calculate(conn)
    finally:
        conn.close()


@router.get("/commercial-priority")
def daily_acquisition_commercial_priority():
    """QG-02 evidence-tiered commercial prioritization, read-only."""
    conn = get_conn()
    try:
        return {"ok": True, **QG02.report(conn)}
    finally:
        conn.close()


@router.get("/development-readiness")
def daily_acquisition_development_readiness():
    """QG-03 research and guarded commercial review funnel, read-only."""
    conn = get_conn()
    try:
        return {"ok": True, **QG03.report(conn)}
    finally:
        conn.close()


@router.get("/source-quality")
def daily_acquisition_source_quality():
    """QG-04 actual attribution, contact ROI and safe source recovery."""
    conn = get_conn()
    try:
        return QG04.report(conn)
    finally:
        conn.close()


@router.get("/strategy-feedback")
def daily_acquisition_strategy_feedback():
    """QG-05 matched-scope research-policy evaluation, read-only."""
    conn = get_conn()
    try:
        return QG05.report(conn)
    finally:
        conn.close()


@router.get("/search-novelty")
def daily_acquisition_search_novelty():
    """QG-06 recent executed-query repetition and bounded research priorities."""
    conn=get_conn()
    try:
        return QG06.report(conn)
    finally:
        conn.close()


@router.get("/commercial-review")
def daily_acquisition_commercial_review():
    """QG-07 evidence-backed human category/official-contact work queue."""
    conn=get_conn()
    try:
        data=QG07.report(conn)
        data["ai_summary"]=QG07AI.summary(conn)
        for item in data["candidates"]:
            item["ai_review"]=QG07AI.lookup(
                conn,item["candidate_id"],item["review_hash"]
            )
        return data
    finally:
        conn.close()


@router.get("/ai-action-routing")
def daily_acquisition_ai_action_routing():
    """QG-08 real Agent queue routing from grounded automatic advice."""
    conn=get_conn()
    try:
        data=QG08.report(conn)
    finally:
        conn.close()
    queue=AGENT_WORK.queue_snapshot(limit=500)
    assigned=[{
        "candidate_id":x.get("source_ref"),
        "company_name":x.get("company_name"),
        "state":x.get("state"),
        "next_action":x.get("qg08_next_action"),
    } for x in queue.get("auto",[])
      if x.get("qg08_research_only")]
    data["real_agent_research_queue"]=assigned
    data["real_research_assigned"]=len(assigned)
    return data


@router.get("/independent-evidence")
def daily_acquisition_independent_evidence():
    """QG-09 actual third-party search progress, without trade claims."""
    conn=get_conn()
    try:
        return QG09.report(conn)
    finally:
        conn.close()


@router.get("/source-verification")
def daily_acquisition_source_verification():
    """QG-10 original third-party page checks and provenance statistics."""
    conn=get_conn()
    try:
        return QG10.report(conn)
    finally:
        conn.close()


@router.get("/buyer-supply")
def daily_acquisition_buyer_supply():
    """QG-11 zero-yield buyer-source shift and retrieval quality."""
    conn=get_conn()
    try:
        return QG11.report(conn)
    finally:
        conn.close()


@router.get("/candidate-conversion")
def daily_acquisition_candidate_conversion():
    """QG-12 official source/allowed next action for new buyers."""
    conn=get_conn()
    try:
        return QG12.report(conn)
    finally:
        conn.close()


@router.get("/held-independent-watch")
def daily_acquisition_held_independent_watch():
    """QG-13 safe secondary-source searches for held buyers."""
    conn=get_conn()
    try:
        return QG13.report(conn)
    finally:
        conn.close()


@router.get("/commercial-review/{candidate_id}")
def daily_acquisition_commercial_review_detail(candidate_id: str):
    conn=get_conn()
    try:
        return QG07.preflight(conn,candidate_id)
    except ValueError as exc:
        raise HTTPException(404,str(exc))
    finally:
        conn.close()


@router.post("/commercial-review/{candidate_id}")
def daily_acquisition_commercial_review_record(candidate_id: str,payload: QG07HumanReviewIn):
    """Explicit manual evidence review; cannot promote, prepare or send mail."""
    conn=get_conn()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
            result=QG07.record(
                conn,candidate_id,decision=payload.decision,
                review_hash=payload.review_hash,note=payload.note,
                actor="web_human",
            )
            conn.commit()
            return result
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


def _require_verified_human_session(request: Request, conn) -> dict:
    """Fail-closed verified human session lookup; NEVER defaults to Alex."""
    actor_user_id = str(getattr(getattr(request, "state", None), "crm_user_id", None) or "").strip()
    if not actor_user_id:
        raise HTTPException(401, "需要已验证的人工登录会话，禁止匿名或默认身份操作")
    row = conn.execute(
        "SELECT id, username, display_name, role, status FROM crm_users WHERE id=?",
        (actor_user_id,),
    ).fetchone()
    if not row or str(row["status"] or "").lower() != "active":
        raise HTTPException(401, "员工会话无效或账号已停用")
    role = str(row["role"] or "").lower()
    if role not in {"admin", "sales"}:
        raise HTTPException(403, "当前账号角色无权执行商业审核操作")
    return {"id": str(row["id"]), "username": row["username"], "display_name": row["display_name"], "role": role}


@router.get("/research-only/pending-review")
def daily_acquisition_research_only_pending_review(
    request: Request, limit: int = 50, owner_user_id: str | None = None,
):
    """Read-only queue of category research-only admitted customers waiting for
    human commercial review after procurement research completes.
    Admin sees all (or filtered owner); sales employees see only their own customers.
    """
    import prospect_post_promotion_v3 as POST
    conn = get_conn()
    try:
        actor = _require_verified_human_session(request, conn)
        effective_owner = (
            (owner_user_id or None) if actor["role"] == "admin" else actor["id"]
        )
        items = POST.pending_commercial_reviews(conn, owner_user_id=effective_owner, limit=limit)
        return {
            "ok": True,
            "actor_user_id": actor["id"],
            "actor_role": actor["role"],
            "scoped_owner_user_id": effective_owner,
            "count": len(items),
            "items": items,
        }
    finally:
        conn.close()


@router.post("/research-only/{customer_id}/commercial-release")
def daily_acquisition_research_only_commercial_release(
    customer_id: str, payload: ResearchOnlyCommercialReleaseIn, request: Request,
):
    """Explicit human commercial review release for a research-only category
    admission; requires verified admin or owning sales session. Transitions
    atomically ONLY to approval-only first_touch draft preparation."""
    import prospect_post_promotion_v3 as POST
    conn = get_conn()
    try:
        actor = _require_verified_human_session(request, conn)
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = POST.release_research_only_commercial_review(
                conn,
                customer_id,
                actor_user_id=actor["id"],
                actor_role=actor["role"],
                note=payload.note,
            )
            conn.commit()
            return result
        except PermissionError as exc:
            conn.rollback()
            raise HTTPException(403, str(exc))
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409, str(exc))
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


@router.post("/preview")
def daily_acquisition_preview():
    # DA-01 is intentionally read-only.
    return daily_acquisition_status()


@router.post("/runs/today")
def ensure_daily_acquisition_run():
    conn = get_conn()
    try:
        out = DAS.ensure_today_run(conn, runtime=_runtime(), actor="web")
        conn.commit()
        return out
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        conn.close()


@router.get("/runs")
def daily_acquisition_runs(limit: int = 30):
    conn = get_conn()
    try:
        return {"items": DAS.list_runs(conn, limit=limit)}
    finally:
        conn.close()
