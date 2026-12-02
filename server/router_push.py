"""Web Push subscription and acceptance-test endpoints."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from db import get_conn
import web_push_service as PUSH
import multi_sales_push_scope as PUSH_SCOPE


router = APIRouter(prefix="/api/push", tags=["push"])


class SubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class SubscribeIn(BaseModel):
    endpoint: str
    keys: SubscriptionKeys
    user_agent: Optional[str] = None
    device_label: Optional[str] = None


class UnsubscribeIn(BaseModel):
    endpoint: str


class BindingCheckIn(BaseModel):
    endpoint: str


def _employee(request:Request | None):
    user_id=getattr(getattr(request,"state",None),"crm_user_id",None)
    role=getattr(getattr(request,"state",None),"crm_user_role",None)
    if not user_id or not role:
        raise HTTPException(401,"必须使用经验证的个人员工会话")
    return user_id,role


@router.get("/status")
def get_push_status(request: Request = None):
    scoped = PUSH_SCOPE.push_scoped_mode()
    who = _employee(request) if scoped else None
    conn = get_conn()
    try:
        if scoped:
            user_id,role=who
            try:
                mine = PUSH_SCOPE.status_mine(conn,user_id=user_id,role=role)
                status = PUSH.status(conn)
                # The browser needs VAPID's public key to register a device.
                # Keep global subscriber counts and alert details private.
                return {**mine, **{k: status[k] for k in
                    ('enabled','configured','public_key','key_error','interval_seconds')}}
            except PUSH_SCOPE.PushScopeError as exc:
                raise HTTPException(403,str(exc)) from exc
        return {"ok": True, **PUSH.status(conn)}
    finally:
        conn.close()


@router.post("/subscribe")
def subscribe(payload: SubscribeIn, request: Request = None):
    user_id = _employee(request)[0] if PUSH_SCOPE.push_scoped_mode() else None
    conn = get_conn()
    try:
        # Establish the current open-work baseline before the device's opt-in
        # timestamp, so old approvals/human gates are not replayed as new alerts.
        if not PUSH_SCOPE.push_scoped_mode():
            PUSH.reconcile_sources(conn, queue=False)
        try:
            item = PUSH.upsert_subscription(
                conn,
                endpoint=payload.endpoint,
                p256dh=payload.keys.p256dh,
                auth=payload.keys.auth,
                user_agent=payload.user_agent,
                device_label=payload.device_label,
                user_id=user_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        conn.commit()
        return {"ok": True, "subscription": item}
    finally:
        conn.close()


@router.post('/binding-check')
def check_device_binding(payload: BindingCheckIn, request: Request = None):
    """Verify THIS device endpoint, not another browser's aggregate count."""
    scoped=PUSH_SCOPE.push_scoped_mode()
    who=_employee(request) if scoped else None
    conn=get_conn()
    try:
        if scoped:
            PUSH_SCOPE.status_mine(conn,user_id=who[0],role=who[1])
        row=conn.execute(
            """SELECT 1 FROM web_push_subscriptions WHERE endpoint=? AND enabled=1
                 AND (CAST(? AS TEXT) IS NULL OR user_id=?) LIMIT 1""",
            (payload.endpoint,who[0] if who else None,who[0] if who else None),
        ).fetchone()
        return {'ok':True,'bound':bool(row)}
    finally:
        conn.close()


@router.delete("/subscription")
def unsubscribe(payload: UnsubscribeIn, request: Request = None):
    user_id = _employee(request)[0] if PUSH_SCOPE.push_scoped_mode() else None
    conn = get_conn()
    try:
        try:
            changed = PUSH.disable_subscription(conn, payload.endpoint,user_id=user_id)
        except ValueError as exc:
            raise HTTPException(403,str(exc)) from exc
        conn.commit()
        return {"ok": True, "disabled": changed}
    finally:
        conn.close()


@router.post("/test")
def test_push(request: Request = None):
    user_id = _employee(request)[0] if PUSH_SCOPE.push_scoped_mode() else None
    conn = get_conn()
    try:
        try:
            queued = PUSH.queue_test(conn,user_id=user_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
        # Send immediately for interactive iPhone acceptance instead of waiting
        # for the periodic worker interval.
        delivery = PUSH.send_pending(conn,source_key=queued['source_key'])
        conn.commit()
        return {"ok": True, **queued, "delivery": delivery}
    finally:
        conn.close()
