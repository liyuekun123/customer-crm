"""P1-04 approval-gated commercial Email draft adapter.

This service reuses the already persisted AI-authored reply and the existing
thread-preserving Email draft builder. Quote rows are structured data only;
no deterministic English customer-facing prose is generated here.
"""
from __future__ import annotations

from typing import Any

import approval_budget_service as ABS
import email_ai_service as EAIS
import opportunity_commercial_service as OCS
import services as SV
from db import now_str


VERSION = "opportunity-commercial-draft-v1"
_ACTIVE = {"draft", "awaiting_approval", "approved", "scheduled", "sending"}


def _active_for_task(conn, task_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT * FROM email_outbox WHERE task_id=? AND status IN
           ('draft','awaiting_approval','approved','scheduled','sending')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    return dict(row) if row else None


def _analysis_matches_request(analysis: dict, assessment: dict) -> tuple[bool, str | None]:
    actions = {str(x or "").strip().lower() for x in analysis.get("requested_actions") or []}
    requested = set(assessment.get("requested_work") or [])
    if "quote" in requested and "quote" not in actions:
        return False, "saved_analysis_no_longer_confirms_quote_request"
    if "sample" in requested and "sample" not in actions:
        return False, "saved_analysis_no_longer_confirms_sample_request"
    if "quote" in requested:
        analyzed_products = {
            str(x or "").strip().upper()
            for x in analysis.get("requested_products") or []
            if str(x or "").strip()
        }
        needed_products = {
            str(x or "").strip().upper()
            for x in assessment.get("products") or []
            if str(x or "").strip()
        }
        if not needed_products or not needed_products.issubset(analyzed_products):
            return False, "saved_analysis_product_scope_does_not_cover_quote"
    return True, None


def _ai_authored_commercial_draft(
    conn, inbound_id: str, analysis: dict, assessment: dict,
    *, clarification: bool = False,
) -> dict[str, Any]:
    """Reuse the actual AI reply; never substitute canned sample/doc wording."""
    inbound, _context = EAIS.build_context(conn, inbound_id)
    authored = str(analysis.get("reply_body") or "").strip()
    if not authored:
        raise EAIS.EmailAIServiceError(
            "saved_ai_reply_body_missing: AI must draft the commercial response")
    if clarification and "product" in set(assessment.get("missing_required") or []):
        # A missing requested grade must not turn into a canned clarification.
        # Only reuse a genuine model question; otherwise request AI review.
        if "?" not in authored and "？" not in authored:
            raise EAIS.EmailAIServiceError(
                "ai_clarification_does_not_ask_for_missing_product")
    normalized = {
        "risk_flags": [],
        "reply_subject": analysis.get("reply_subject") or inbound.get("subject") or "",
        "reply_body": authored,
        "requested_products": analysis.get("requested_products") or [],
        "requested_actions": analysis.get("requested_actions") or [],
    }
    email_id = EAIS._create_reply_draft(
        conn, inbound, normalized, enforce_approval_budget=False
    )
    if not email_id:
        raise EAIS.EmailAIServiceError("AI commercial reply did not produce a usable draft")
    now = now_str()
    conn.execute(
        "UPDATE email_reply_analysis SET reply_outbox_id=?,updated_at=? WHERE id=?",
        (email_id, now, analysis["id"]),
    )
    SV.log_change(
        conn, "email_reply_analysis", analysis["id"], "reply_outbox_id",
        None, email_id,
        reason=f"{VERSION}：复用 AI 原始商务回复，未生成固定客户可见文案；仍须人工审批",
        actor="opportunity_worker",
    )
    result = EAIS.get_analysis(conn, inbound_id) or dict(analysis)
    result.update({
        "created_draft": True,
        "created_from_current_analysis": True,
        "reply_outbox_id": email_id,
        "quote_readiness": {"required": False, "ready": False, "missing_prices": []},
        "ai_authored_commercial_copy": True,
        "commercial_execution_kind": "clarification" if clarification else "execution",
    })
    return result


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("commercial_reply")
def generate_for_task(conn, task_id: str, *, clarification: bool = False) -> dict[str, Any]:
    raw = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not raw:
        return {"status":"blocked","block_reason":"task_not_found","outbox_id":None,"created_draft":False,"channel":"email"}
    task = dict(raw)
    if task.get("status") != "open":
        return {"status":"blocked","block_reason":"task_not_open","outbox_id":None,"created_draft":False,"channel":"email"}
    if str(task.get("task_type") or "") != "opportunity_prepare_quote_sample":
        return {"status":"blocked","block_reason":"not_commercial_opportunity_task","outbox_id":None,"created_draft":False,"channel":"email"}
    opportunity_id = str(task.get("opportunity_id") or "").strip()
    if not opportunity_id:
        return {"status":"blocked","block_reason":"missing_opportunity_id","outbox_id":None,"created_draft":False,"channel":"email","requires_human":True}

    existing = _active_for_task(conn, task_id)
    if existing:
        return {
            "status":"attachment_pending" if existing["status"] == "draft" else "generated",
            "outbox_id":existing["id"], "created_draft":False, "channel":"email",
            "attachment_pending":existing["status"] == "draft",
            "reused":True,
        }

    assessment = OCS.assess(conn, opportunity_id, fetch_quote_history=False)
    if clarification:
        if not (
            assessment.get("status") == "needs_clarification"
            and assessment.get("requested_work")
            and assessment.get("missing_required")
        ):
            return {
                "status":"blocked", "block_reason":"commercial_clarification_not_applicable",
                "outbox_id":None, "created_draft":False, "channel":"email",
                "requires_human":False, "commercial_assessment":assessment,
            }
    elif assessment.get("status") != "ready":
        return {
            "status":"blocked", "block_reason":"commercial_facts_not_ready",
            "outbox_id":None, "created_draft":False, "channel":"email",
            "requires_human":False, "commercial_assessment":assessment,
        }
    evidence = assessment.get("evidence") or {}
    inbound_id = str(evidence.get("inbound_id") or "").strip()
    if str(evidence.get("channel") or "").lower() != "email" or not inbound_id:
        return {
            "status":"blocked", "block_reason":"commercial_email_source_missing",
            "outbox_id":None, "created_draft":False, "channel":"email",
            "requires_human":False, "commercial_assessment":assessment,
        }

    analysis = EAIS.get_analysis(conn, inbound_id)
    if not analysis:
        return {"status":"blocked","block_reason":"current_reply_analysis_missing","outbox_id":None,"created_draft":False,"channel":"email","requires_human":False}
    if analysis.get("status") != "analyzed" or analysis.get("risk_flags"):
        return {"status":"blocked","block_reason":"current_reply_analysis_not_safe","outbox_id":None,"created_draft":False,"channel":"email","requires_human":True}
    if not clarification:
        matches, mismatch = _analysis_matches_request(analysis, assessment)
        if not matches:
            return {"status":"blocked","block_reason":mismatch,"outbox_id":None,"created_draft":False,"channel":"email","requires_human":False}

    existing_analysis_outbox = str(analysis.get("reply_outbox_id") or "").strip()
    if existing_analysis_outbox:
        row = conn.execute(
            "SELECT id,status,task_id FROM email_outbox WHERE id=?",
            (existing_analysis_outbox,),
        ).fetchone()
        if row and str(row["status"] or "") not in _ACTIVE:
            return {
                "status":"blocked", "block_reason":f"analysis_reply_outbox_already_terminal:{row['status']}",
                "outbox_id":None, "created_draft":False, "channel":"email",
                "requires_human":False,
            }

    budget = ABS.check(conn, "email", acquire_write_lock=True,customer_id=task["customer_id"])
    if not budget.get("allowed"):
        return {
            "status":"approval_cap_reached", "block_reason":"approval_cap_reached:" + str(budget.get("block_reason") or "unknown"),
            "outbox_id":None, "created_draft":False, "channel":"email",
            "approval_budget":budget,
        }

    try:
        if clarification:
            result = _ai_authored_commercial_draft(
                conn, inbound_id, analysis, assessment, clarification=True
            )
        elif "quote" in set(assessment.get("requested_work") or []):
            result = EAIS.create_draft_from_current_analysis(
                conn, inbound_id, actor="opportunity_worker"
            )
        else:
            result = _ai_authored_commercial_draft(
                conn, inbound_id, analysis, assessment
            )
    except EAIS.EmailAIServiceError as exc:
        return {
            "status":"blocked", "block_reason":str(exc), "outbox_id":None,
            "created_draft":False, "channel":"email", "requires_human":True,
        }

    outbox_id = str(result.get("reply_outbox_id") or "").strip()
    if not outbox_id:
        return {"status":"blocked","block_reason":"commercial_draft_missing_outbox","outbox_id":None,"created_draft":False,"channel":"email"}
    outbox_row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (outbox_id,)).fetchone()
    if not outbox_row:
        return {"status":"blocked","block_reason":"commercial_draft_outbox_not_found","outbox_id":None,"created_draft":False,"channel":"email"}
    outbox = dict(outbox_row)

    old_task_id = str(outbox.get("task_id") or "").strip() or None
    if old_task_id != task_id:
        if old_task_id:
            source_task = conn.execute(
                "SELECT opportunity_id FROM tasks WHERE id=?", (old_task_id,)
            ).fetchone()
            if not source_task or str(source_task["opportunity_id"] or "") != opportunity_id:
                return {
                    "status":"blocked", "block_reason":"commercial_draft_task_opportunity_mismatch",
                    "outbox_id":None, "created_draft":False, "channel":"email",
                    "requires_human":True,
                }
        conn.execute(
            "UPDATE email_outbox SET task_id=?,updated_at=? WHERE id=?",
            (task_id, now_str(), outbox_id),
        )
        SV.log_change(
            conn, "email_outbox", outbox_id, "task_id", old_task_id, task_id,
            reason=(
                f"{VERSION}：将客户回复商业草稿归属到 Opportunity 商业执行 Task {task_id}；"
                "保留原 inbound/thread 关联，仍须人工审批"
            ),
            actor="opportunity_worker",
        )

    # Record deterministic scope on the Task for transport-stage audit. This is
    # internal metadata only and grants no approval/send authority.
    work = ",".join(str(x) for x in assessment.get("requested_work") or [])
    questions = ",".join(str(x) for x in assessment.get("non_blocking_questions") or [])
    products = ",".join(str(x) for x in assessment.get("products") or [])
    execution_kind = "clarification" if clarification else "execution"
    markers = [
        f"commercial_work={work or '-'}",
        f"commercial_questions={questions or '-'}",
        f"commercial_products={products or '-'}",
        f"commercial_execution_kind={execution_kind}",
    ]
    note = str(task.get("note") or "")
    missing_markers = [marker for marker in markers if marker not in note]
    if missing_markers:
        conn.execute(
            "UPDATE tasks SET note=?,updated_at=? WHERE id=?",
            ((note.rstrip() + "\n" + "\n".join(missing_markers)).strip(), now_str(), task_id),
        )

    refreshed = conn.execute(
        "SELECT id,status,approval_status,attachments_json FROM email_outbox WHERE id=?",
        (outbox_id,),
    ).fetchone()
    attachment_pending = bool(refreshed and refreshed["status"] == "draft")
    quote_readiness = result.get("quote_readiness") or {}
    return {
        "status":"attachment_pending" if attachment_pending else "generated",
        "outbox_id":outbox_id,
        "created_draft":bool(result.get("created_draft")),
        "channel":"email",
        "attachment_pending":attachment_pending,
        "commercial_assessment":assessment,
        "quote_readiness":quote_readiness,
        "missing_prices":quote_readiness.get("missing_prices") or [],
        "missing_price_policy":"editable_blank_not_holding_reply",
        "analysis_id":analysis.get("id"),
        "inbound_id":inbound_id,
        "relinked_from_task_id":old_task_id,
        "commercial_execution_kind": execution_kind,
        "approved":False,
        "scheduled":False,
        "sent":False,
    }
