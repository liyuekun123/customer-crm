"""CRM V3 additive API: opportunities and conservative next-action advice."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from db import get_conn
import opportunity_service as OS
import opportunity_sample_service as OSSAMPLE
import existing_customer_growth_service as RETAINED_GROWTH

router = APIRouter(prefix="/api/v3", tags=["v3"])


class OpportunityCreate(BaseModel):
    title: Optional[str] = None
    source_candidate_id: Optional[str] = None
    stage: str = "new"
    priority: str = "normal"
    product_codes: List[str] = Field(default_factory=list)
    application: Optional[str] = None
    demand_summary: Optional[str] = None
    commercial_context: Optional[str] = None
    next_action: Optional[str] = None
    next_action_at: Optional[str] = None
    blocker: Optional[str] = None
    owner: Optional[str] = None


class OpportunityPatch(BaseModel):
    title: Optional[str] = None
    stage: Optional[str] = None
    priority: Optional[str] = None
    product_codes: Optional[List[str]] = None
    application: Optional[str] = None
    demand_summary: Optional[str] = None
    commercial_context: Optional[str] = None
    next_action: Optional[str] = None
    next_action_at: Optional[str] = None
    blocker: Optional[str] = None
    owner: Optional[str] = None
    closed_reason: Optional[str] = None
    actual_payment_terms: Optional[str] = None
    payment_on_time: Optional[int] = None
    payment_note: Optional[str] = None
    reason: Optional[str] = None


class SampleShipmentIn(BaseModel):
    courier: Optional[str] = None
    tracking_no: Optional[str] = None
    shipped_at: str
    shipping_details: Optional[str] = None
    requested_qty: Optional[str] = None
    reason: Optional[str] = None


class SampleDeliveryIn(BaseModel):
    delivered_at: str
    feedback_after_days: int = Field(default=7, ge=1, le=90)
    reason: Optional[str] = None


class SampleFeedbackIn(BaseModel):
    note: Optional[str] = None
    reason: Optional[str] = None


def _raise(exc: OS.OpportunityError):
    raise HTTPException(exc.status_code, str(exc))


@router.get("/opportunity-stages")
def opportunity_stages():
    return {
        "stages": [{"value": s, "label": OS.STAGE_LABELS[s]} for s in OS.STAGES],
        "priorities": list(OS.PRIORITIES),
    }


@router.get("/existing-customer-growth")
def existing_customer_growth_summary(limit: int = 100):
    """Read-only aggregate of evidence-backed opportunities in existing accounts."""
    conn = get_conn()
    try:
        return RETAINED_GROWTH.summary(conn, limit=limit)
    finally:
        conn.close()


@router.get("/customers/{customer_id}/growth")
def existing_customer_growth_detail(customer_id: str):
    conn = get_conn()
    try:
        result = RETAINED_GROWTH.project_customer(conn, customer_id)
        if result.get("error") == "customer_not_found":
            raise HTTPException(404, "customer not found")
        return result
    finally:
        conn.close()


@router.get("/opportunities")
def opportunities(customer_id: str = "", stage: str = "", active_only: bool = False, limit: int = 200):
    conn = get_conn()
    try:
        return {"items": OS.list_opportunities(
            conn, customer_id=customer_id or None, stage=stage or None,
            active_only=active_only, limit=limit,
        )}
    except OS.OpportunityError as exc:
        _raise(exc)
    finally:
        conn.close()


@router.get("/opportunities/summary")
def opportunity_summary():
    conn = get_conn()
    try:
        return OS.summary(conn)
    finally:
        conn.close()


@router.get("/customers/{customer_id}/opportunity-cards")
def customer_opportunity_cards(customer_id: str, active_only: bool = False, limit: int = 100):
    conn = get_conn()
    try:
        return OS.customer_opportunity_cards(
            conn, customer_id, active_only=active_only, limit=limit,
        )
    except OS.OpportunityError as exc:
        _raise(exc)
    finally:
        conn.close()


@router.post("/customers/{customer_id}/opportunities")
def create_opportunity(customer_id: str, payload: OpportunityCreate):
    conn = get_conn()
    try:
        item = OS.create_opportunity(conn, customer_id, **payload.model_dump(), actor="web")
        conn.commit()
        return item
    except OS.OpportunityError as exc:
        conn.rollback()
        _raise(exc)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/opportunities/{opportunity_id}")
def get_opportunity(opportunity_id: str, card: bool = False):
    conn = get_conn()
    try:
        return (
            OS.opportunity_card(conn, opportunity_id)
            if card else OS.get_opportunity(conn, opportunity_id)
        )
    except OS.OpportunityError as exc:
        _raise(exc)
    finally:
        conn.close()


@router.patch("/opportunities/{opportunity_id}")
def patch_opportunity(opportunity_id: str, payload: OpportunityPatch):
    conn = get_conn()
    try:
        values = payload.model_dump(exclude_unset=True)
        reason = values.pop("reason", None)
        item = OS.update_opportunity(conn, opportunity_id, values, actor="web", reason=reason)
        conn.commit()
        return item
    except OS.OpportunityError as exc:
        conn.rollback()
        _raise(exc)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/opportunities/{opportunity_id}/samples")
def opportunity_samples(opportunity_id: str):
    conn = get_conn()
    try:
        OS.get_opportunity(conn, opportunity_id)
        items = OSSAMPLE.list_for_opportunity(conn, opportunity_id)
        return {"opportunity_id": opportunity_id, "total": len(items), "items": items}
    except OS.OpportunityError as exc:
        _raise(exc)
    finally:
        conn.close()


@router.post("/samples/{sample_id}/shipment")
def record_sample_shipment(sample_id: str, payload: SampleShipmentIn):
    conn = get_conn()
    try:
        item = OSSAMPLE.record_shipment(
            conn, sample_id,
            courier=payload.courier,
            tracking_no=payload.tracking_no,
            shipped_at=payload.shipped_at,
            shipping_details=payload.shipping_details,
            requested_qty=payload.requested_qty,
            actor="web",
        )
        conn.commit()
        return {"ok": True, "sample": item}
    except ValueError as exc:
        conn.rollback()
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/samples/{sample_id}/delivery")
def record_sample_delivery(sample_id: str, payload: SampleDeliveryIn):
    conn = get_conn()
    try:
        result = OSSAMPLE.record_delivery(
            conn, sample_id,
            delivered_at=payload.delivered_at,
            feedback_after_days=payload.feedback_after_days,
            actor="web",
        )
        conn.commit()
        return {"ok": True, **result}
    except (ValueError, OS.OpportunityError) as exc:
        conn.rollback()
        status = exc.status_code if isinstance(exc, OS.OpportunityError) else 400
        raise HTTPException(status, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/samples/{sample_id}/feedback-complete")
def complete_sample_feedback(sample_id: str, payload: SampleFeedbackIn):
    conn = get_conn()
    try:
        item = OSSAMPLE.complete_feedback(
            conn, sample_id, note=payload.note or payload.reason, actor="web"
        )
        conn.commit()
        return {"ok": True, "sample": item}
    except ValueError as exc:
        conn.rollback()
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/opportunities/{opportunity_id}/next-action")
def next_action(opportunity_id: str):
    conn = get_conn()
    try:
        return OS.next_best_action(conn, opportunity_id)
    except OS.OpportunityError as exc:
        _raise(exc)
    finally:
        conn.close()
