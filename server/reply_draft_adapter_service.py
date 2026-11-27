"""P2-06 safe adapter from routed reply tasks to approval-gated email drafts."""
from __future__ import annotations
import os
from typing import Any

import email_ai_service as EAIS
import customer_followup_policy_v2_reply_router as ROUTER

ALLOWED = {"reply_prepare_quote", "reply_prepare_material"}
HANDLED_OUTBOX_STATES = {"draft", "awaiting_approval", "approved", "scheduled", "sending", "sent"}
EXPECTED_ACTION = {
    "reply_prepare_quote": "prepare_quote",
    "reply_prepare_material": "prepare_requested_material",
}


def _enabled() -> bool:
    return str(os.getenv("POLICY_V2_REPLY_DRAFT_ENABLED", "0")).strip().lower() in {"1", "true", "yes", "on"}


def generate_for_task(conn, task_id: str) -> dict[str, Any]:
    if not _enabled():
        return {
            "status":"blocked", "block_reason":"policy_v2_reply_draft_disabled",
            "outbox_id":None, "requires_human":True,
        }
    raw = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not raw:
        return {"status":"blocked", "block_reason":"task_not_found", "outbox_id":None}
    task = dict(raw)
    task_type = str(task.get("task_type") or "")
    if task.get("status") != "open":
        return {"status":"blocked", "block_reason":"task_not_open", "outbox_id":None}
    if task_type not in ALLOWED:
        return {"status":"blocked", "block_reason":"unsupported_reply_route", "outbox_id":None}
    customer_id = str(task.get("customer_id") or "").strip()
    if not customer_id:
        return {"status":"blocked", "block_reason":"missing_customer_id", "outbox_id":None}
    route = ROUTER.route_customer(conn, customer_id)
    if not route.get("authoritative_candidate") or route.get("evidence_level") != "customer_inbound":
        return {"status":"blocked", "block_reason":"reply_route_not_authoritative", "outbox_id":None}
    if route.get("next_action") != EXPECTED_ACTION.get(task_type):
        return {"status":"blocked", "block_reason":"reply_route_action_mismatch", "outbox_id":None}
    source_event_id = str(task.get("source_event_id") or task.get("event_id") or "").strip()
    if not source_event_id:
        return {"status":"blocked", "block_reason":"missing_source_event", "outbox_id":None}
    if str(route.get("source_event_id") or "").strip() != source_event_id:
        return {"status":"blocked", "block_reason":"reply_route_event_mismatch", "outbox_id":None}
    inbound = conn.execute(
        "SELECT id,customer_id,event_id FROM email_inbound WHERE event_id=? ORDER BY received_at_bj DESC,id DESC LIMIT 1",
        (source_event_id,),
    ).fetchone()
    if not inbound:
        return {"status":"blocked", "block_reason":"email_inbound_not_found", "outbox_id":None}
    inbound = dict(inbound)
    if str(inbound.get("customer_id") or "").strip() != customer_id:
        return {"status":"blocked", "block_reason":"inbound_customer_mismatch", "outbox_id":None}
    existing = conn.execute(
        """SELECT id,status,approval_status,task_id FROM email_outbox
           WHERE reply_to_inbound_id=?
           ORDER BY created_at DESC,id DESC""",
        (inbound["id"],),
    ).fetchall()
    for row in existing:
        row = dict(row)
        if str(row.get("status") or "") in HANDLED_OUTBOX_STATES:
            return {
                "status":"already_handled", "block_reason":"inbound_reply_already_exists",
                "outbox_id":row["id"], "existing_status":row.get("status"),
                "created_draft":False, "approval_required":True,
            }

    result = EAIS.analyze_inbound(conn, inbound["id"], create_draft=True, actor="policy_v2_worker")
    outbox_id = str(result.get("reply_outbox_id") or "").strip() or None
    if not outbox_id:
        return {
            "status":"blocked", "block_reason":"safe_draft_not_created", "outbox_id":None,
            "analysis_status":result.get("status"), "risk_flags":result.get("risk_flags") or [],
        }
    outbox = conn.execute(
        "SELECT id,status,approval_status,task_id FROM email_outbox WHERE id=?", (outbox_id,)
    ).fetchone()
    if not outbox:
        return {"status":"blocked", "block_reason":"outbox_not_found", "outbox_id":None}
    outbox = dict(outbox)
    if outbox.get("status") not in {"draft", "awaiting_approval"}:
        return {"status":"blocked", "block_reason":"outbox_not_approval_gated", "outbox_id":outbox_id}
    # Keep the routed Task as the durable owner; this grants no approval/send authority.
    if outbox.get("task_id") != task_id:
        conn.execute("UPDATE email_outbox SET task_id=? WHERE id=?", (task_id, outbox_id))
    return {
        "status":"generated", "outbox_id":outbox_id, "created_draft":True,
        "approval_required":True, "outbox_status":outbox.get("status"),
        "attachment_pending":outbox.get("status") == "draft",
        "task_type":task_type,
    }
