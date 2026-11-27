"""P2-02 read-only Policy V2 projector."""
from __future__ import annotations
from collections import Counter
from typing import Any
import customer_followup_policy_v2 as P
import customer_lifecycle_service as L

ACTIVE_OPPORTUNITY = {"qualified", "quote_sample", "trial", "negotiating", "won"}

def _one(conn, sql: str, args: tuple[Any, ...]):
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None

def _execution(conn, cid):
    email = _one(conn, """SELECT id,status,approval_status,needs_attention FROM email_outbox
        WHERE customer_id=? AND status NOT IN ('sent','sent_archive_failed','cancelled')
        ORDER BY updated_at DESC,id DESC LIMIT 1""", (cid,))
    wa = _one(conn, """SELECT id,status,approval_status,needs_attention FROM whatsapp_outbox
        WHERE customer_id=? AND status NOT IN ('sent','cancelled')
        ORDER BY updated_at DESC,id DESC LIMIT 1""", (cid,))
    ev = {"email_outbox": email, "whatsapp_outbox": wa}
    rows = [x for x in (email, wa) if x]
    if any(int(x.get("needs_attention") or 0) for x in rows):
        return "needs_human", "outbox_needs_attention", ev
    if any(x.get("approval_status") == "awaiting_approval" for x in rows):
        return "awaiting_approval", "outbox_awaiting_approval", ev
    statuses = {str(x.get("status") or "") for x in rows}
    if "sending" in statuses: return "sending", "outbox_sending", ev
    if statuses & {"approved", "scheduled", "awaiting_confirmation"}:
        return "scheduled", "outbox_scheduled", ev
    task = _one(conn, """SELECT id,task_type,inferred_task_type,processing_state FROM tasks
        WHERE customer_id=? AND status='open'
        ORDER BY COALESCE(updated_at,created_at,due_date) DESC,id DESC LIMIT 1""", (cid,))
    ev["open_task"] = task
    if task:
        kind = str(task.get("task_type") or task.get("inferred_task_type") or "")
        if str(task.get("processing_state") or "") in {"claimed","processing","running"}:
            return "researching", "task_processing", ev
        if kind in {"waiting_reply","no_reply_followup"}:
            return "waiting_reply", "open_waiting_reply_task", ev
        if kind in {"contact_research","bounce_recovery","internal_review","human_review"}:
            return "researching", "open_research_or_review_task", ev
    return "idle", "no_active_execution", ev

def _relationship(conn, customer, current):
    cid = str(customer["id"]); ev = {}
    if customer.get("merged_into"):
        return "stopped", "customer_merged", {"merged_into": customer.get("merged_into")}
    if customer.get("excluded") or current.get("state") == "do_not_contact":
        return "do_not_contact", "customer_excluded_or_dnc", {"exclude_reason": customer.get("exclude_reason")}
    opp = _one(conn, """SELECT id,stage,priority,next_action,next_action_at FROM sales_opportunities
        WHERE customer_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""", (cid,))
    ev["latest_opportunity"] = opp
    if opp and opp.get("stage") in ACTIVE_OPPORTUNITY:
        return "active_opportunity", "active_sales_opportunity", ev
    if opp and opp.get("stage") == "engaged": return "engaged", "engaged_sales_opportunity", ev
    if current.get("state") == "active_opportunity": return "active_opportunity", "v1_active_opportunity", ev
    if current.get("state") == "replied": return "engaged", "reliable_customer_reply", ev
    if current.get("state") in {"paused","low_frequency"}: return "nurture", "paused_or_low_frequency", ev
    if current.get("state") in {"waiting_reply","scheduled","awaiting_approval","contacted"}:
        return "contacted", "outreach_started", ev
    if current.get("state") == "ready_for_outreach": return "ready_for_outreach", "ready_for_outreach", ev
    if current.get("state") == "research": return "research", "research_in_progress", ev
    if current.get("state") == "stopped": return "stopped", "v1_stopped", ev
    return "prospect", "prospect_default", ev

def project_customer(conn, customer_id: str):
    row = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row: return {"customer_id": customer_id, "read_only": True, "error": "customer_not_found"}
    customer = dict(row); current = L.classify_customer(conn, customer_id)
    relationship, rr, re = _relationship(conn, customer, current)
    execution, er, ee = _execution(conn, customer_id)
    tier = "A" if relationship in {"engaged","qualified","active_opportunity"} else "unclassified"
    tr = "direct_business_engagement" if tier == "A" else "tier_scoring_not_enabled"
    return {
        "policy_version": P.POLICY_VERSION, "read_only": True, "customer_id": customer_id,
        "customer_name": customer.get("name"),
        "current": {"legacy_status": customer.get("status"), "lifecycle_state": customer.get("lifecycle_state"),
                    "classified_state": current.get("state"), "classified_reason": current.get("reason")},
        "projected": {"account_tier": tier, "relationship_state": relationship,
                      "execution_state": execution, "disposition_code": None,
                      "opportunity_stage": (re.get("latest_opportunity") or {}).get("stage")},
        "reason": {"relationship": rr, "execution": er, "account_tier": tr,
                   "disposition": "deferred_to_p2_03"},
        "evidence": {"current": current.get("evidence") or {}, "relationship": re,
                     "execution": ee, "account_tier": {"basis": relationship}},
        "mutation_contract": {"write_back": False, "task_mutation": False,
                              "outbound_mutation": False, "schedule_mutation": False},
    }

def project_all(conn, *, limit=2000, operational_only=True):
    cap=max(1,min(int(limit or 2000),10000))
    # Keep the same operational cohort definition used by the audited baseline:
    # merged/excluded rows are omitted except legacy rows whose V1 lifecycle
    # projector still exposes them as explicit stopped/DNC states.
    where="WHERE merged_into IS NULL AND COALESCE(excluded,0)=0" if operational_only else ""
    rows=conn.execute(f"SELECT id FROM customers {where} ORDER BY id LIMIT ?",(cap,)).fetchall()
    items=[project_customer(conn,str(r["id"])) for r in rows]
    count=lambda key: dict(sorted(Counter(key(x) for x in items).items()))
    return {"policy_version":P.POLICY_VERSION,"read_only":True,"operational_only":operational_only,
            "checked":len(items),"current_state_counts":count(lambda x:x["current"]["classified_state"]),
            "projected_relationship_counts":count(lambda x:x["projected"]["relationship_state"]),
            "projected_execution_counts":count(lambda x:x["projected"]["execution_state"]),
            "projected_tier_counts":count(lambda x:x["projected"]["account_tier"]),"items":items,
            "mutation_contract":{"write_back":False,"task_mutation":False,
                                 "outbound_mutation":False,"schedule_mutation":False}}
