"""Deterministic transport signals for CRM V3 Opportunities.

A real transport success must not cause the Opportunity materializer to immediately
recreate the same customer-facing stage action.  This service bridges authoritative
Email/WhatsApp sent evidence into one durable wait-for-reply Task.

It never drafts, approves, schedules, or sends anything and never infers customer
intent.  Semantic reply handling remains with reply-review / opportunity handoff.
"""
from __future__ import annotations

import datetime
import json
from typing import Any

from db import IdGen, now_str
from importers import common as C
import opportunity_service as OPS
import services as SV


VERSION = "opportunity-sent-signal-v1"
MARKER = "【V3 Opportunity Sent Wait v1】"

# Only sends produced by an Opportunity-owned customer-facing Task participate.
# reply_review is handled separately below: the transport signal may create a
# wait node after the approved reply is really sent, but semantic stage changes
# are allowed only from already-persisted reply analysis (quote/sample).
SOURCE_TASK_TYPES = frozenset({
    "first_touch",
    "opportunity_clarify_need",
    "opportunity_follow_quote_sample",
    "opportunity_trial_feedback",
    "opportunity_resolve_terms",
    "opportunity_contact_followup",
    "opportunity_prepare_quote_sample",
})

_WAIT_DAYS = {
    "first_touch": 3,
    "opportunity_clarify_need": 3,
    "opportunity_follow_quote_sample": 3,
    "opportunity_trial_feedback": 7,
    "opportunity_resolve_terms": 3,
    "opportunity_contact_followup": 7,
    "opportunity_prepare_quote_sample": 3,
    "reply_quote": 3,
    "reply_sample": 3,
    "reply_response": 3,
}


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except (TypeError, ValueError):
        return None


def _due_at(sent_at: str | None, task_type: str) -> str:
    base = _dt(sent_at) or datetime.datetime.now()
    target = base + datetime.timedelta(days=int(_WAIT_DAYS.get(task_type, 3)))
    target = target.replace(hour=10, minute=0, second=0, microsecond=0)
    return target.strftime("%Y-%m-%d %H:%M:%S")


def _existing_signal_task(
    conn, *, opportunity_id: str,
    source_task_id: str | None = None,
    source_event_id: str | None = None,
) -> dict | None:
    # Any historical state counts. Re-applying a transport terminal result must
    # never create a second wait after the first wait was completed/cancelled.
    if source_task_id:
        row = conn.execute(
            """SELECT * FROM tasks
               WHERE opportunity_id=? AND source_task_id=?
                 AND trigger_type='opportunity_sent_wait'
               ORDER BY created_at,id LIMIT 1""",
            (opportunity_id, source_task_id),
        ).fetchone()
    elif source_event_id:
        row = conn.execute(
            """SELECT * FROM tasks
               WHERE opportunity_id=? AND source_event_id=?
                 AND trigger_type='opportunity_sent_wait'
               ORDER BY created_at,id LIMIT 1""",
            (opportunity_id, source_event_id),
        ).fetchone()
    else:
        row = None
    return dict(row) if row else None


def _json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if not value:
        return []
    try:
        parsed = json.loads(str(value))
    except Exception:
        return []
    return [str(x).strip() for x in parsed if str(x).strip()] if isinstance(parsed, list) else []


def _reply_opportunity_context(
    conn, *, customer_id: str, reply_to_inbound_id: str | None,
) -> dict[str, Any] | None:
    inbound_id = str(reply_to_inbound_id or "").strip()
    if not inbound_id:
        return None
    inbound = conn.execute(
        """SELECT id,event_id FROM email_inbound
           WHERE id=? AND customer_id=?""",
        (inbound_id, customer_id),
    ).fetchone()
    if not inbound or not inbound["event_id"]:
        return None
    opp_rows = conn.execute(
        """SELECT DISTINCT opportunity_id
           FROM tasks
           WHERE customer_id=? AND event_id=? AND task_type='reply_review'
             AND opportunity_id IS NOT NULL
           ORDER BY opportunity_id""",
        (customer_id, inbound["event_id"]),
    ).fetchall()
    opportunity_ids = [str(r["opportunity_id"]) for r in opp_rows if r["opportunity_id"]]
    if len(opportunity_ids) != 1:
        return None
    analysis = conn.execute(
        """SELECT status,requested_actions_json
           FROM email_reply_analysis
           WHERE inbound_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (inbound_id,),
    ).fetchone()
    if not analysis or analysis["status"] not in {"analyzed", "needs_review"}:
        return None
    actions = {x.lower() for x in _json_list(analysis["requested_actions_json"])}
    if "quote" in actions:
        signal_type = "reply_quote"
    elif "sample" in actions:
        signal_type = "reply_sample"
    else:
        return None
    return {
        "opportunity_id": opportunity_ids[0],
        "source_task_type": signal_type,
        "reply_event_id": inbound["event_id"],
        "reply_to_inbound_id": inbound_id,
    }


def on_outbound_sent(
    conn,
    *,
    task_id: str | None,
    customer_id: str,
    event_id: str | None,
    sent_at: str | None,
    channel: str,
    source_ref_id: str | None = None,
    reply_to_inbound_id: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Apply one authoritative outbound-sent signal idempotently."""
    tid = str(task_id or "").strip()
    reply_context = None
    if tid:
        raw_task = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND customer_id=?", (tid, customer_id)
        ).fetchone()
        if not raw_task:
            return {"applied": False, "reason": "task_not_found", "wait_task_id": None}
        task = dict(raw_task)
        opportunity_id = str(task.get("opportunity_id") or "").strip()
        if not opportunity_id:
            return {"applied": False, "reason": "task_not_linked_to_opportunity", "wait_task_id": None}
        original_task_type = str(task.get("task_type") or "").strip()
        if original_task_type == "reply_review":
            reply_context = _reply_opportunity_context(
                conn, customer_id=customer_id,
                reply_to_inbound_id=reply_to_inbound_id,
            )
            if (
                reply_context
                and str(reply_context.get("opportunity_id") or "") == opportunity_id
            ):
                task_type = str(reply_context.get("source_task_type") or "reply_response")
            else:
                # A human-approved reply to a verified Opportunity-linked customer
                # response still needs a wait node, but without a persisted semantic
                # quote/sample signal it must not change the Opportunity stage.
                task_type = "reply_response"
        else:
            task_type = original_task_type
        if task_type not in SOURCE_TASK_TYPES and task_type not in {
            "reply_quote", "reply_sample", "reply_response",
        }:
            return {
                "applied": False, "reason": "source_task_type_not_transport_bridged",
                "task_type": task_type, "opportunity_id": opportunity_id,
                "wait_task_id": None,
            }
    else:
        reply_context = _reply_opportunity_context(
            conn, customer_id=customer_id, reply_to_inbound_id=reply_to_inbound_id,
        )
        if not reply_context:
            return {
                "applied": False, "reason": "missing_task_id",
                "wait_task_id": None,
            }
        opportunity_id = reply_context["opportunity_id"]
        task_type = reply_context["source_task_type"]

    opp = OPS.get_opportunity(conn, opportunity_id)
    if opp.get("customer_id") != customer_id:
        return {
            "applied": False, "reason": "opportunity_customer_mismatch",
            "opportunity_id": opportunity_id, "wait_task_id": None,
        }
    if opp.get("stage") in OPS.CLOSED_STAGES:
        return {
            "applied": False, "reason": "opportunity_closed",
            "opportunity_id": opportunity_id, "stage": opp.get("stage"),
            "wait_task_id": None,
        }

    existing = _existing_signal_task(
        conn, opportunity_id=opportunity_id,
        source_task_id=tid or None, source_event_id=event_id,
    )
    if existing:
        return {
            "applied": False, "reason": "sent_signal_already_applied",
            "opportunity_id": opportunity_id, "stage": opp.get("stage"),
            "wait_task_id": existing["id"], "wait_task_status": existing.get("status"),
            "reused": True,
        }

    stage_before = str(opp.get("stage") or "")
    stage_after = stage_before
    if task_type == "first_touch" and stage_before == "ready_to_contact":
        opp = OPS.update_opportunity(
            conn, opportunity_id, {"stage": "contacted"},
            actor="opportunity_signal",
            reason=(
                f"{VERSION}：Task {tid} 已有真实 {channel} 发送证据"
                + (f" / event {event_id}" if event_id else "")
                + "，商机从待触达进入已触达"
            ),
        )
        stage_after = "contacted"
    elif task_type in {"reply_quote", "reply_sample"} and stage_before == "qualified":
        opp = OPS.update_opportunity(
            conn, opportunity_id, {"stage": "quote_sample"},
            actor="opportunity_signal",
            reason=(
                f"{VERSION}：客户已明确提出"
                + ("报价" if task_type == "reply_quote" else "样品")
                + f"需求，且回复邮件已有真实 {channel} 发送证据"
                + (f" / event {event_id}" if event_id else "")
                + "，商机进入报价/样品跟进阶段"
            ),
        )
        stage_after = "quote_sample"
    elif task_type == "opportunity_prepare_quote_sample" and stage_before == "qualified":
        task_note = str((task or {}).get("note") or "")
        work_line = next(
            (line.split("=", 1)[1].strip() for line in task_note.splitlines()
             if line.startswith("commercial_work=")),
            "",
        )
        work = {x.strip() for x in work_line.split(",") if x.strip() and x.strip() != "-"}
        execution_kind = next(
            (line.split("=", 1)[1].strip() for line in task_note.splitlines()
             if line.startswith("commercial_execution_kind=")),
            "execution",
        )
        if execution_kind == "execution" and work.intersection({"quote", "sample"}):
            opp = OPS.update_opportunity(
                conn, opportunity_id, {"stage": "quote_sample"},
                actor="opportunity_signal",
                reason=(
                    f"{VERSION}：Opportunity 商业执行 Task {tid} 已真实发送"
                    + ("报价/样品" if len(work.intersection({'quote','sample'})) > 1 else ("报价" if 'quote' in work else "样品"))
                    + "内容，商机进入报价/样品跟进阶段"
                ),
            )
            stage_after = "quote_sample"

    sample_tracking = None
    if task_type == "opportunity_prepare_quote_sample" and task:
        task_note = str(task.get("note") or "")
        work_line = next(
            (line.split("=", 1)[1].strip() for line in task_note.splitlines()
             if line.startswith("commercial_work=")),
            "",
        )
        work = {x.strip() for x in work_line.split(",") if x.strip() and x.strip() != "-"}
        execution_kind = next(
            (line.split("=", 1)[1].strip() for line in task_note.splitlines()
             if line.startswith("commercial_execution_kind=")),
            "execution",
        )
        if execution_kind == "execution" and "sample" in work:
            question_line = next(
                (line.split("=", 1)[1].strip() for line in task_note.splitlines()
                 if line.startswith("commercial_questions=")),
                "",
            )
            questions = {
                x.strip() for x in question_line.split(",")
                if x.strip() and x.strip() != "-"
            }
            product_line = next(
                (line.split("=", 1)[1].strip() for line in task_note.splitlines()
                 if line.startswith("commercial_products=")),
                "",
            )
            if not product_line or product_line == "-":
                product_line = next(
                    (line.split("=", 1)[1].strip() for line in task_note.splitlines()
                     if line.startswith("products=")),
                    "",
                )
            products = [
                x.strip() for x in product_line.split(",")
                if x.strip() and x.strip() not in {"-", "未明确"}
            ]
            import opportunity_sample_service as OSSAMPLE
            sample_tracking = OSSAMPLE.ensure_from_request(
                conn,
                opportunity_id=opportunity_id,
                source_task_id=tid,
                source_event_id=event_id,
                product_codes=products,
                details_missing=bool(questions.intersection({"sample_quantity", "sample_shipping_details"})),
                actor=actor,
            )

    due = _due_at(sent_at, task_type)
    note = "\n".join([
        MARKER,
        f"signal_version={VERSION}",
        f"opportunity_id={opportunity_id}",
        f"source_task_id={tid}",
        f"source_task_type={task_type}",
        f"source_event_id={event_id or ''}",
        f"source_ref_id={source_ref_id or ''}",
        f"source_channel={str(channel or '').lower()}",
        f"sent_at={sent_at or ''}",
        f"opportunity_stage_at_send={stage_after}",
        "只依据真实发送证据进入等待回复；到期后先核对真实回复，再决定后续。禁止自动发送。",
    ])
    wait_id = C.add_structured_task(
        conn,
        IdGen(conn, "tasks", "TSK"),
        customer_id,
        opportunity_id=opportunity_id,
        action=f"等待商机客户回复：{opp.get('title') or opportunity_id}",
        due_date=due,
        kind="waiting",
        priority=("A" if str(opp.get("priority") or "") == "high" else "B"),
        note=note,
        is_send=0,
        task_type="opportunity_wait_reply",
        trigger_type="opportunity_sent_wait",
        trigger_at=due,
        max_attempts=1,
        requires_approval=False,
        auto_policy=None,
        policy={
            "on_reply": "analyze_reply",
            "on_no_reply": "prepare_followup",
            "on_bounce": "disable_bounced_contact",
            "after_max_attempts": "low_frequency",
            "channel": str(channel or "").lower() if str(channel or "").lower() in {"email", "whatsapp"} else "any",
            "allow_channel_switch": False,
            "requires_approval": False,
        },
        source_task_id=tid or None,
        source_event_id=event_id,
        next_worker_at=due,
    )
    SV.log_change(
        conn, "tasks", wait_id, "status", None, "open",
        reason=(
            f"{VERSION}：真实 {channel} 发送完成后创建 Opportunity 等待回复节点；"
            "仅等待/核验，不创建外发"
        ),
        actor=actor,
    )
    return {
        "applied": True,
        "reason": "sent_signal_applied",
        "opportunity_id": opportunity_id,
        "stage_before": stage_before,
        "stage_after": stage_after,
        "wait_task_id": wait_id,
        "wait_due_at": due,
        "source_task_id": tid,
        "source_task_type": task_type,
        "source_event_id": event_id,
        "source_ref_id": source_ref_id,
        "channel": str(channel or "").lower(),
        "creates_outbox": False,
        "approves": False,
        "schedules": False,
        "sample_tracking": sample_tracking,
        "sends": False,
    }
