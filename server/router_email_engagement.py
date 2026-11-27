"""Owner-scoped CRM email engagement API. Public edge ingestion is HMAC-only."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import sqlite3
from contextlib import closing

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from typing import Literal

import company_runtime_scope as SCOPE
import email_outbox_service as OUTBOX
import email_engagement_service as ENG
import email_engagement_edge_publish as EDGE
from db import get_conn

router = APIRouter(tags=["email-engagement"])


def _actor(request: Request) -> str:
    # The production 4193 employee application authenticates every request
    # through its signed scoped middleware and sets this server-only object.
    # The legacy app uses separate CRM_MULTI_USER_AUTH request state instead.
    verified = getattr(request.state, "verified_person", None)
    if isinstance(verified, dict):
        if (verified.get("status") == "active"
                and verified.get("role") in {"admin", "sales"}
                and verified.get("id")):
            return str(verified["id"])
        raise HTTPException(401, "Verified employee required")
    if (os.environ.get("CRM_MULTI_USER_AUTH") != "1"
            or os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED") != "1"):
        raise HTTPException(423, "Signed employee workspace required")
    actor = getattr(request.state, "crm_user_id", None)
    if not actor or getattr(request.state, "crm_user_role", None) not in {
            "admin", "sales"}:
        raise HTTPException(401, "Verified employee required")
    return str(actor)


def _ro():
    path = SCOPE.selected_db()
    conn = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=6)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _verify_active(conn, actor: str) -> None:
    row = conn.execute("SELECT status FROM crm_users WHERE id=?", (actor,)).fetchone()
    if not row or row[0] != "active":
        raise HTTPException(403, "Employee session revoked")


def _own_email(conn, actor: str, email_id: str) -> dict:
    row = conn.execute(
        """SELECT e.*, c.owner_user_id AS customer_owner
             FROM email_outbox e
             JOIN customers c ON c.id=e.customer_id
            WHERE e.id=?""", (email_id,),
    ).fetchone()
    if (not row or row["sales_owner_user_id"] != actor
            or row["customer_owner"] != actor
            or not row["mailbox_account_id"]):
        # Neither enumerate private EML IDs nor assume legacy unbound mail is owned.
        raise HTTPException(404, "Email not found")
    return dict(row)

def _own_contact(conn, actor: str, contact_id: str) -> dict:
    row = conn.execute(
        """SELECT x.id,x.customer_id,c.owner_user_id
             FROM contacts x JOIN customers c ON c.id=x.customer_id
            WHERE x.id=?""", (contact_id,),
    ).fetchone()
    if not row or row["owner_user_id"] != actor:
        raise HTTPException(404, "Contact not found")
    return dict(row)


def _manage_customer(conn, actor: str, customer_id: str) -> None:
    row = conn.execute(
        "SELECT owner_user_id FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    admin = conn.execute(
        "SELECT role FROM crm_users WHERE id=?", (actor,)
    ).fetchone()
    if not row or (row[0] != actor and not (
            actor == "usr_alex" and admin and admin[0] == "admin")):
        raise HTTPException(404, "Customer not found")


def _global_admin(conn, actor: str) -> None:
    row = conn.execute(
        "SELECT role FROM crm_users WHERE id=?", (actor,)
    ).fetchone()
    if actor != "usr_alex" or not row or row[0] != "admin":
        raise HTTPException(403, "Owner admin required")


class TrackingSwitchIn(BaseModel):
    enabled: bool


def _revoke_active_manifests(conn, customer_id: str | None = None) -> int:
    query = "SELECT email_id FROM email_engagement_manifests WHERE enabled=1"
    args = ()
    if customer_id:
        query += " AND customer_id=?"
        args = (customer_id,)
    ids = [row[0] for row in conn.execute(query, args)]
    for email_id in ids:
        ENG.revoke(conn, email_id)
    return len(ids)


@router.get("/api/employee-workspace/engagement/v1/switches")
def get_global_tracking_switch(request: Request):
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        _global_admin(conn, actor)
        return {"ok": True, **ENG.tracking_switches(conn),
                "tracking_mode": ENG.effective_mode(conn),
                "explicit_global_switch": ENG.live_switch_explicit(conn),
                "runtime_enabled": ENG.active_for_tests_or_consent(conn)}


@router.post("/api/employee-workspace/engagement/v1/switches")
def set_global_tracking_switch(payload: TrackingSwitchIn, request: Request):
    actor = _actor(request)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _verify_active(conn, actor)
        _global_admin(conn, actor)
        if not ENG.switches_ready(conn):
            raise HTTPException(409, "Tracking switch schema unavailable")
        revoked = _revoke_active_manifests(conn) if not payload.enabled else 0
        if payload.enabled and os.environ.get("CRM_EMAIL_ENGAGEMENT_EDGE_READY") != "1":
            raise HTTPException(409, "Tracking edge unavailable; cannot enable live mode")
        conn.execute(
            """INSERT INTO email_engagement_global_switch
              (id,enabled,updated_by,updated_at_utc) VALUES(1,?,?,?)
              ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,
                updated_by=excluded.updated_by,updated_at_utc=excluded.updated_at_utc""",
            (int(payload.enabled), actor, ENG.utc_now()),
        )
        import services as SV
        SV.log_change(conn, "email_engagement_global_switch", "1", "enabled",
                      "manual_review", "on" if payload.enabled else "off",
                      reason="Owner changed effective global tracking runtime", actor=actor)
        conn.commit()
        return {"ok": True, **ENG.tracking_switches(conn),
                "tracking_mode": ENG.effective_mode(conn),
                "runtime_enabled": ENG.active_for_tests_or_consent(conn),
                "revoked_existing": revoked, "sent_email": False}
    except ENG.EngagementError as exc:
        conn.rollback()
        raise HTTPException(409, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/api/employee-workspace/engagement/v1/customers/{customer_id}/switch")
def get_customer_tracking_switch(customer_id: str, request: Request):
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        _manage_customer(conn, actor, customer_id)
        return {"ok": True, "customer_id": customer_id,
                "tracking_mode": ENG.effective_mode(conn),
                **ENG.tracking_switches(conn, customer_id)}


@router.post("/api/employee-workspace/engagement/v1/customers/{customer_id}/switch")
def set_customer_tracking_switch(customer_id: str, payload: TrackingSwitchIn,
                                 request: Request):
    actor = _actor(request)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _verify_active(conn, actor)
        _manage_customer(conn, actor, customer_id)
        if not ENG.switches_ready(conn):
            raise HTTPException(409, "Tracking switch schema unavailable")
        revoked = _revoke_active_manifests(conn, customer_id) if not payload.enabled else 0
        conn.execute(
            """INSERT INTO email_engagement_customer_switches
              (customer_id,enabled,updated_by,updated_at_utc) VALUES(?,?,?,?)
              ON CONFLICT(customer_id) DO UPDATE SET enabled=excluded.enabled,
                updated_by=excluded.updated_by,updated_at_utc=excluded.updated_at_utc""",
            (customer_id, int(payload.enabled), actor, ENG.utc_now()),
        )
        import services as SV
        SV.log_change(conn, "email_engagement_customer_switches", customer_id,
                      "enabled", "manual_review", "on" if payload.enabled else "off",
                      reason="Owner changed customer tracking preference", actor=actor)
        conn.commit()
        return {"ok": True, "customer_id": customer_id,
                "tracking_mode": ENG.effective_mode(conn),
                **ENG.tracking_switches(conn, customer_id),
                "revoked_existing": revoked, "sent_email": False}
    except ENG.EngagementError as exc:
        conn.rollback()
        raise HTTPException(409, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class ContactPermissionIn(BaseModel):
    allowed: bool
    legal_basis: Literal["explicit_consent", "documented_legitimate_interest"]
    evidence_ref: str = Field(min_length=8, max_length=500)
    expires_at_utc: str | None = None


@router.get("/api/employee-workspace/engagement/v1/contacts/{contact_id}/permission")
def contact_tracking_permission(contact_id: str, request: Request):
    """Show the signed-in owner's recorded evidence; no implied permission."""
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        _own_contact(conn, actor, contact_id)
        if not ENG.schema_ready(conn):
            return {"ok": True, "contact_id": contact_id,
                    "schema_ready": False, "permission": None,
                    "can_grant_now": False}
        mode = os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE", "off")
        can_grant_now = (
            ENG.owner_test_permission_allowed(conn, actor, contact_id)
            if mode == "owner_test" else
            (mode == "live" and ENG.active_for_tests_or_consent())
        )
        row = conn.execute(
            """SELECT allowed,legal_basis,policy_version,evidence_ref,
                      recorded_by,recorded_at_utc,expires_at_utc,revoked_at_utc
                 FROM email_engagement_permissions WHERE contact_id=?""",
            (contact_id,),
        ).fetchone()
        return {"ok": True, "contact_id": contact_id,
                "schema_ready": True, "can_grant_now": can_grant_now,
                "permission": dict(row) if row else None}


@router.post("/api/employee-workspace/engagement/v1/contacts/{contact_id}/permission")
def record_contact_permission(contact_id: str, payload: ContactPermissionIn,
                              request: Request):
    """Operator records policy evidence; it never sends/approves a message."""
    actor = _actor(request)
    if (payload.allowed
            and os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE") != "owner_test"
            and os.environ.get("CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED") != "1"):
        raise HTTPException(423, "Approved tracking privacy policy is required")
    if payload.expires_at_utc:
        try:
            expiry = dt.datetime.fromisoformat(
                payload.expires_at_utc.replace("Z", "+00:00"))
            if expiry.tzinfo is None or expiry <= dt.datetime.now(dt.timezone.utc):
                raise ValueError()
        except ValueError as exc:
            raise HTTPException(422, "Invalid permission expiry") from exc
        # Use one comparable UTC representation for the service-side expiry gate.
        expires_at_utc = expiry.astimezone(dt.timezone.utc).isoformat(
            timespec="seconds")
    else:
        expires_at_utc = None
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _verify_active(conn, actor)
        contact = _own_contact(conn, actor, contact_id)
        if payload.allowed:
            owner_test = os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE") == "owner_test"
            if owner_test and not ENG.owner_test_permission_allowed(
                    conn, actor, contact_id):
                raise HTTPException(423, "Self-test mailbox scope is required")
            if (not owner_test and
                    os.environ.get("CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED") != "1"):
                raise HTTPException(423, "Approved tracking privacy policy is required")
        if not ENG.schema_ready(conn):
            raise HTTPException(409, "Engagement schema unavailable")
        now=ENG.utc_now()
        if not payload.allowed:
            # Revoke all existing tokens first, while preserving link redirects.
            ids = [r[0] for r in conn.execute(
                "SELECT email_id FROM email_engagement_manifests WHERE contact_id=?",
                (contact_id,))]
            for email_id in ids:
                ENG.revoke(conn,email_id)
        conn.execute(
            """INSERT INTO email_engagement_permissions
              (contact_id,customer_id,allowed,legal_basis,policy_version,
               evidence_ref,recorded_by,recorded_at_utc,expires_at_utc,revoked_at_utc)
              VALUES(?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(contact_id) DO UPDATE SET
               allowed=excluded.allowed,legal_basis=excluded.legal_basis,
               policy_version=excluded.policy_version,evidence_ref=excluded.evidence_ref,
               recorded_by=excluded.recorded_by,recorded_at_utc=excluded.recorded_at_utc,
               expires_at_utc=excluded.expires_at_utc,
               revoked_at_utc=excluded.revoked_at_utc""",
            (contact_id,contact["customer_id"],int(payload.allowed),
             payload.legal_basis,"opt-in-v1",payload.evidence_ref,actor,now,
             expires_at_utc, None if payload.allowed else now),
        )
        import services as SV
        SV.log_change(conn,"email_engagement_permissions",contact_id,"allowed",
                      "manual_review","authorized" if payload.allowed else "revoked",
                      reason="Tracking legal-basis evidence: "+payload.evidence_ref,
                      actor=actor)
        conn.commit()
        return {"ok":True,"contact_id":contact_id,
                "tracking_permission":bool(payload.allowed),
                "approval_or_send_triggered":False}
    except ENG.EngagementError as exc:
        conn.rollback()
        raise HTTPException(409,str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/api/employee-workspace/engagement/v1/status")
def engagement_status(request: Request):
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        ready = ENG.schema_ready(conn)
        mode = ENG.effective_mode(conn)
        eligible = ENG.active_for_tests_or_consent(conn) and (
            mode != "owner_test" or actor == "usr_alex")
        switches = ENG.tracking_switches(conn)
    return {"ok": True, "schema_ready": ready,
            "enabled": eligible and switches["global_enabled"],
            "tracking_mode": mode,
            "global_enabled": switches["global_enabled"],
            "does_not_auto_send": True}


@router.get("/api/employee-workspace/engagement/v1/emails/{email_id}")
def email_signals(email_id: str, request: Request):
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        row = _own_email(conn, actor, email_id)
        if not ENG.schema_ready(conn):
            return {"ok": True, "email_id": email_id, "signals": [],
                    "ready": False}
        manifest = conn.execute(
            "SELECT enabled,rendered_hash,policy_version,created_at_utc "
            "FROM email_engagement_manifests WHERE email_id=?", (email_id,),
        ).fetchone()
        integrity_ok = bool(
            manifest and manifest["enabled"]
            and manifest["rendered_hash"] == OUTBOX.compute_content_hash(row)
            and ENG.tracking_artifacts_valid(conn, row)
        )
        rollup = conn.execute(
            "SELECT * FROM email_engagement_rollups WHERE email_id=?", (email_id,),
        ).fetchone()
        signals = [s for s in ENG.customer_signals(
            conn, row["customer_id"], actor=actor, limit=100)
            if s["email_id"] == email_id]
        return {"ok": True, "email_id": email_id, "ready": True,
                "tracking": dict(manifest) if manifest else None,
                "tracking_integrity_ok": integrity_ok,
                "rollup": dict(rollup) if rollup else None,
                "signals": signals}


@router.get("/api/employee-workspace/engagement/v1/customers/{customer_id}")
def customer_signals(customer_id: str, request: Request, limit: int = 30):
    actor = _actor(request)
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
        if not conn.execute(
                "SELECT 1 FROM customers WHERE id=? AND owner_user_id=?",
                (customer_id,actor)).fetchone():
            raise HTTPException(404, "Customer not found")
        if not ENG.schema_ready(conn):
            return {"ok": True, "customer_id": customer_id,
                    "signals": [], "email_rollups": [],
                    "is_buyer_statement": False}
        capped_limit = max(1, min(int(limit), 100))
        signals = ENG.customer_signals(
            conn, customer_id, actor=actor, limit=capped_limit)
        # Sent-mail read model only. Both customer ownership and the original
        # sender/verified mailbox must match the signed employee; a customer's
        # ordinary draft list is intentionally not used to infer engagement.
        email_rollups = [dict(row) for row in conn.execute(
            """SELECT e.id AS email_id,e.crm_event_id,e.subject,e.sent_at,
                      m.enabled AS tracking_enabled,
                      r.first_open_utc,r.last_open_utc,r.open_requests,
                      r.unique_open_windows,r.click_requests,
                      r.qualified_clicks,r.unique_clicked_links,r.last_click_utc
                 FROM email_engagement_rollups r
                 JOIN email_engagement_manifests m ON m.email_id=r.email_id
                 JOIN email_outbox e ON e.id=r.email_id
                WHERE e.customer_id=? AND e.sales_owner_user_id=?
                  AND m.sender_user_id=? AND e.mailbox_account_id IS NOT NULL
                  AND e.status IN ('sent','sent_archive_failed')
                ORDER BY e.sent_at DESC,e.id DESC LIMIT ?""",
            (customer_id, actor, actor, capped_limit),
        )]
        return {"ok": True, "customer_id": customer_id,
                "signals": signals, "email_rollups": email_rollups,
                "is_buyer_statement": False}


class PrepareTrackingIn(BaseModel):
    expected_content_hash: str | None = Field(default=None, min_length=64, max_length=64)


@router.post("/api/employee-workspace/engagement/v1/emails/{email_id}/prepare")
def prepare_email_tracking(email_id: str, request: Request,
                           payload: PrepareTrackingIn | None = None):
    actor = _actor(request)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _verify_active(conn, actor)
        mail = _own_email(conn, actor, email_id)
        if payload and payload.expected_content_hash:
            expected = payload.expected_content_hash
            if (mail.get("content_hash") != expected
                    or OUTBOX.compute_content_hash(mail) != expected):
                raise HTTPException(409, "邮件在追踪准备前已变化，请刷新预览重新批准")
        if not ENG.active_for_tests_or_consent(conn):
            raise HTTPException(423, "Tracking runtime is off or edge unavailable")
        result = ENG.prepare(conn, email_id, actor)
        conn.commit()
        return {"ok": True, **result}
    except ENG.EngagementError as exc:
        conn.rollback()
        raise HTTPException(409, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/api/employee-workspace/engagement/v1/emails/{email_id}/revoke")
def revoke_email_tracking(email_id: str, request: Request):
    actor = _actor(request)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _verify_active(conn, actor)
        _own_email(conn, actor, email_id)
        if not ENG.schema_ready(conn):
            raise HTTPException(409, "Engagement schema unavailable")
        ENG.revoke(conn, email_id)
        conn.commit()
        return {"ok": True, "email_id": email_id, "tracking_revoked": True,
                "smtp_unchanged": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/api/employee-workspace/engagement/v1/edge-sync")
def edge_sync_status(request: Request):
    """Owner-only cloud backlog health, without exposing token or CRM identities."""
    actor = _actor(request)
    if actor != os.environ.get("CRM_ENGAGEMENT_OWNER_TEST_OWNER", "usr_alex"):
        raise HTTPException(403, "Tracking operations owner required")
    with closing(_ro()) as conn:
        _verify_active(conn, actor)
    try:
        return {"ok":True, **EDGE.sync_status()}
    except EDGE.EdgePublishError as exc:
        raise HTTPException(503, str(exc)) from exc


class EdgeObservation(BaseModel):
    event_id: str = Field(min_length=8, max_length=100)
    token: str | None = Field(default=None, min_length=30, max_length=100)
    token_hash: str | None = Field(default=None, min_length=64, max_length=64)
    kind: str
    occurred_at_utc: str
    method: str = "GET"
    bot_suspected: bool = False


@router.post("/track/internal/ingest")
async def receive_edge_observation(request: Request):
    """HMAC authentication bypasses gateway only for a separate trusted channel.

    No caller may supply customer_id, contact_id, evidence confidence, or grade.
    All fields are resolved from an approved and sent CRM email token.
    """
    secret = os.environ.get("CRM_ENGAGEMENT_INGEST_SECRET", "")
    if len(secret) < 32:
        raise HTTPException(404, "Not enabled")
    raw = await request.body()
    if len(raw) > 4096:
        raise HTTPException(413, "Event too large")
    when = request.headers.get("X-Engagement-Timestamp", "")
    sig = request.headers.get("X-Engagement-Signature", "")
    try:
        sec = int(when)
    except ValueError as exc:
        raise HTTPException(401, "Invalid signature") from exc
    if abs(dt.datetime.now(dt.timezone.utc).timestamp()-sec) > 300:
        raise HTTPException(401, "Expired signature")
    expected = hmac.new(secret.encode(), when.encode()+b"."+raw,
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(401, "Invalid signature")
    try:
        payload = EdgeObservation.model_validate_json(raw)
    except Exception as exc:
        raise HTTPException(422, "Invalid event schema") from exc
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not ENG.active_for_tests_or_consent(conn):
            raise HTTPException(404, "Tracking runtime is disabled")
        result = ENG.observe(
            conn, event_id=payload.event_id, token=payload.token,
            token_hash=payload.token_hash,
            kind=payload.kind, observed_at_utc=payload.occurred_at_utc,
            method=payload.method, bot_suspected=payload.bot_suspected)
        conn.commit()
        return {"ok": True, **result}
    except ENG.EngagementError as exc:
        conn.rollback()
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
