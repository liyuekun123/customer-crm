"""The ORIGINAL V3 opportunities/samples API under signed employee identity.

No second opportunity implementation: reuse the legacy V3 Pydantic contract,
opportunity_service and opportunity_sample_service. Shared business read and
exact customer-owner business writes are different permissions.
"""
from __future__ import annotations

from fastapi import HTTPException

import router_v3 as V3
import opportunity_service as OS
import opportunity_sample_service as SAMPLE
import multi_sales_original_detail_m638 as DETAIL
import multi_sales_original_views_m631 as VIEWS
import multi_sales_formal_business as BUSINESS


def _error(exc:Exception):
    return HTTPException(
        exc.status_code if isinstance(exc,OS.OpportunityError) else 400,
        str(exc))


def stage_options(conn,uid):
    VIEWS._verified(conn,uid)
    return {"stages":[{"value":s,"label":OS.STAGE_LABELS[s]}
                      for s in OS.STAGES],"priorities":list(OS.PRIORITIES)}


def _opportunity(conn,uid,oid):
    VIEWS._verified(conn,uid)
    try:result=OS.get_opportunity(conn,oid)
    except OS.OpportunityError as exc:raise _error(exc) from exc
    DETAIL._customer(conn,uid,result["customer_id"])
    return result


def single(conn,uid,oid,*,card=False):
    result=_opportunity(conn,uid,oid)
    if card:
        cards=DETAIL.opportunity_cards(conn,uid,result["customer_id"])
        for item in cards["items"]:
            if item["id"]==oid:return item
        # The owner-protected list is limited to a safe visible range. Do
        # not fall back to unfiltered V3 card exposing private employee tasks.
        raise HTTPException(404,"商机不在当前安全展示范围")
    return result


def samples(conn,uid,oid):
    _opportunity(conn,uid,oid)
    rows=SAMPLE.list_for_opportunity(conn,oid)
    return {"opportunity_id":oid,"total":len(rows),"items":rows}


def create(database,uid,cid,payload:V3.OpportunityCreate):
    def work(conn):
        BUSINESS._active_owner(conn,uid,cid)
        try:
            return OS.create_opportunity(conn,cid,**payload.model_dump(),actor=uid)
        except OS.OpportunityError as exc:raise _error(exc) from exc
    return BUSINESS._tx(database,work)


def edit(database,uid,oid,payload:V3.OpportunityPatch):
    def work(conn):
        opp=_opportunity(conn,uid,oid)
        BUSINESS._active_owner(conn,uid,opp["customer_id"])
        values=payload.model_dump(exclude_unset=True)
        reason=values.pop("reason",None)
        try:
            return OS.update_opportunity(conn,oid,values,actor=uid,reason=reason)
        except OS.OpportunityError as exc:raise _error(exc) from exc
    return BUSINESS._tx(database,work)


def _sample(conn,uid,sid,allowed):
    VIEWS._verified(conn,uid)
    row=conn.execute("""SELECT s.*,o.customer_id AS verified_customer_id
        FROM opportunity_samples s JOIN sales_opportunities o
          ON o.id=s.opportunity_id AND o.customer_id=s.customer_id
        WHERE s.id=?""",(sid,)).fetchone()
    if not row:raise HTTPException(404,"样品不存在或商机客户归属不一致")
    sample=dict(row)
    BUSINESS._active_owner(conn,uid,sample["verified_customer_id"])
    if sample["status"] not in allowed:
        raise HTTPException(409,"样品当前状态不可执行该操作")
    return sample


def shipment(database,uid,sid,payload:V3.SampleShipmentIn):
    def work(conn):
        _sample(conn,uid,sid,("awaiting_details","awaiting_shipment_confirmation"))
        try:
            item=SAMPLE.record_shipment(conn,sid,courier=payload.courier,
                 tracking_no=payload.tracking_no,shipped_at=payload.shipped_at,
                 shipping_details=payload.shipping_details,
                 requested_qty=payload.requested_qty,actor=uid)
            return {"ok":True,"sample":item}
        except (ValueError,OS.OpportunityError) as exc:raise _error(exc) from exc
    return BUSINESS._tx(database,work)


def delivery(database,uid,sid,payload:V3.SampleDeliveryIn):
    def work(conn):
        _sample(conn,uid,sid,("shipped",))
        try:
            result=SAMPLE.record_delivery(conn,sid,
                delivered_at=payload.delivered_at,
                feedback_after_days=payload.feedback_after_days,actor=uid)
            return {"ok":True,**result}
        except (ValueError,OS.OpportunityError) as exc:raise _error(exc) from exc
    return BUSINESS._tx(database,work)


def feedback(database,uid,sid,payload:V3.SampleFeedbackIn):
    def work(conn):
        _sample(conn,uid,sid,("delivered","feedback_due"))
        try:
            item=SAMPLE.complete_feedback(conn,sid,
                  note=payload.note or payload.reason,actor=uid)
            return {"ok":True,"sample":item}
        except (ValueError,OS.OpportunityError) as exc:raise _error(exc) from exc
    return BUSINESS._tx(database,work)
