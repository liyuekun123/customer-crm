"""P4.4 Gate Recovery executor.

Safe boundary:
- may consume existing accepted evidence;
- may perform bounded official-site contact research, MX verification and
  eligible WhatsApp registration lookup;
- may hand a recovered contact to the existing real AI Provider path;
- may create/reuse only an awaiting_approval outbox.

It never approves, schedules, sends, auto-messages LinkedIn, or bypasses DND.
"""
from __future__ import annotations

import datetime
import json
import re
import threading
import uuid
from typing import Any

from db import get_conn, now_str
import approval_budget_service as ABS
import agent_work_service as AWS
import crm_contact_research_service as CRS
import email_bounce_service as EBS
import notification_service as NS
import prospect_website_research as PWR
import prospect_whatsapp_lookup as PWL
import services as SV
import task_gate_recovery_source_service as TGRS
import task_gate_service as TGS
import task_gate_failure_service as TGF

EXECUTOR_VERSION = "gate-recovery-executor-v1"
_PROCESS_LOCK = threading.Lock()
APPROVAL_CAP_RECHECK_MINUTES = 10
WA_LOOKUP_PENDING_RECHECK_MINUTES = 15
WA_LOOKUP_TRANSIENT_RECHECK_HOURS = 24
_AGENT_SOURCE_RE = re.compile(
    r"(?m)^agent_source=prospect:([^:\s]+):initial(?:-blocked)?\s*$"
)
_AGENT_CHANNEL_RE = re.compile(
    r"(?m)^agent_channel=(email|whatsapp|auto)\s*$", re.I
)


def status() -> dict[str, Any]:
    return {
        "version": EXECUTOR_VERSION,
        "supported_modes": ["shadow", "execute"],
        "background_enabled": False,
        "auto_approve": False,
        "auto_schedule": False,
        "auto_send": False,
        "linkedin_auto_message": False,
    }


def _task(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise TGS.GateError(f"task not found: {task_id}")
    return dict(row)


def _candidate_id(task: dict, gate: dict) -> str | None:
    evidence = gate.get("evidence") or {}
    candidate_id = str(evidence.get("candidate_id") or "").strip()
    if candidate_id:
        return candidate_id
    match = _AGENT_SOURCE_RE.search(str(task.get("note") or ""))
    return match.group(1) if match else None


def _requested_channel(task: dict, gate: dict) -> str:
    if gate.get("gate_type") == "no_confirmed_whatsapp":
        return "whatsapp"
    match = _AGENT_CHANNEL_RE.search(str(task.get("note") or ""))
    if match:
        return match.group(1).lower()
    return "auto"


def _strict_email_contact(conn, customer_id: str) -> dict | None:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=?
                 AND TRIM(COALESCE(email,''))<>''
                 AND verify_result='通过'
                 AND email_mx=1
                 AND COALESCE(is_do_not_send,0)=0
                 AND lower(COALESCE(email_status,''))<>'bounce'
               ORDER BY is_primary DESC,is_fallback DESC,
                        CASE role_class WHEN '采购' THEN 0 WHEN 'R&D' THEN 1
                                        WHEN '老板' THEN 2 ELSE 3 END,
                        id""",
            (customer_id,),
        )
    ]
    return rows[0] if rows else None


def _strict_whatsapp_contact(conn, customer_id: str) -> tuple[dict | None, dict | None]:
    selection = EBS.select_accepted_whatsapp_candidate(conn, customer_id)
    return selection.get("contact"), selection.get("evidence")


def _verify_pending_official_emails(conn, customer_id: str, *, limit: int = 4) -> list[dict]:
    attempts = []
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=?
                 AND TRIM(COALESCE(email,''))<>''
                 AND source LIKE 'Agent官网研究:%'
                 AND (
                   verify_result IS NULL OR verify_result='' OR verify_result='待核验'
                 )
               ORDER BY is_primary DESC,is_fallback DESC,id LIMIT ?""",
            (customer_id, max(1, min(int(limit or 4), 10))),
        )
    ]
    for contact in rows:
        check = AWS._verify_email(conn, contact)
        attempts.append({"contact_id": contact["id"], **check})
    return attempts


def _sync_identity_from_candidate(conn, customer_id: str, candidate_id: str | None) -> list[dict]:
    if not candidate_id:
        return []
    candidate_row = conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE id=? AND crm_customer_id=?""",
        (candidate_id, customer_id),
    ).fetchone()
    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    if not candidate_row or not customer_row:
        return []
    candidate = dict(candidate_row)
    customer = dict(customer_row)
    changes = []
    confidence = str(candidate.get("country_validation_status") or "")
    country = str(candidate.get("country") or "").strip()
    if not str(customer.get("country") or "").strip() and country and confidence in {"confirmed", "likely"}:
        conn.execute(
            "UPDATE customers SET country=?,updated_at=? WHERE id=?",
            (country, now_str(), customer_id),
        )
        SV.log_change(
            conn, "customers", customer_id, "country", customer.get("country"), country,
            reason=f"P4.4 Gate Recovery 使用 Prospect {candidate_id} 已验证国家证据",
            actor="gate_recovery",
        )
        changes.append({"field": "country", "value": country, "source": candidate_id})
        customer["country"] = country

    domain = str(candidate.get("domain") or "").strip()
    if not str(customer.get("domain") or "").strip() and domain:
        conn.execute(
            "UPDATE customers SET domain=?,updated_at=? WHERE id=?",
            (domain, now_str(), customer_id),
        )
        SV.log_change(
            conn, "customers", customer_id, "domain", customer.get("domain"), domain,
            reason=f"P4.4 Gate Recovery 使用已关联 Prospect {candidate_id} 域名证据",
            actor="gate_recovery",
        )
        changes.append({"field": "domain", "value": domain, "source": candidate_id})
    return changes


def _research_official(conn, customer_id: str, *, research_fn=None) -> dict:
    if research_fn is None:
        research_fn = lambda website, products: PWR.research_website(
            website, products, max_pages=PWR.MAX_PAGES
        )
    return CRS.research_customer_contacts(
        conn, customer_id, research_fn=research_fn
    )


def _try_whatsapp_lookup(conn, customer_id: str) -> dict:
    accepted, evidence = _strict_whatsapp_contact(conn, customer_id)
    if accepted:
        return {
            "status": "accepted",
            "contact": accepted,
            "evidence": evidence,
            "lookup": None,
        }
    candidates = PWL.recovery_lookup_candidates(conn, customer_id)
    if not candidates:
        return {
            "status": "no_safe_candidate",
            "contact": None,
            "evidence": None,
            "lookup": None,
        }
    candidate = candidates[0]
    previous_status = str(candidate.get("wa_lookup_status") or "not_checked")
    result = PWL.queue_contact(
        conn, candidate["candidate_id"], candidate["prospect_contact_id"]
    )
    if str(result.get("status") or "") == "registered":
        PWL.activate_registered_official_gateway(conn, candidate["prospect_contact_id"])
        accepted, evidence = _strict_whatsapp_contact(conn, customer_id)
        if accepted:
            return {
                "status": "accepted",
                "contact": accepted,
                "evidence": evidence,
                "lookup": result,
            }
    return {
        "status": str(result.get("status") or "pending"),
        "contact": None,
        "evidence": None,
        "lookup": result,
        "candidate": candidate,
        "previous_status": previous_status,
    }


def _assert_awaiting_approval(conn, outbox_id: str, channel: str) -> dict:
    if channel == "whatsapp":
        row = conn.execute(
            """SELECT id,status,approval_status,approved_at,scheduled_at,executed_at
               FROM whatsapp_outbox WHERE id=?""",
            (outbox_id,),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT id,status,approval_status,approved_at,scheduled_at,sent_at
               FROM email_outbox WHERE id=?""",
            (outbox_id,),
        ).fetchone()
    if not row:
        raise RuntimeError("gate_recovery_outbox_missing")
    outbox = dict(row)
    if (
        str(outbox.get("status") or "") != "awaiting_approval"
        or str(outbox.get("approval_status") or "") != "awaiting_approval"
        or outbox.get("approved_at")
        or outbox.get("scheduled_at")
        or outbox.get("executed_at")
        or outbox.get("sent_at")
    ):
        raise RuntimeError("gate_recovery_outbox_crossed_approval_boundary")
    return outbox


def _draft_with_contact(
    conn,
    *,
    source_task: dict,
    gate: dict,
    candidate_id: str,
    contact: dict,
    channel: str,
    wa_evidence: dict | None = None,
) -> dict:
    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (source_task["customer_id"],)
    ).fetchone()
    if not customer_row:
        return {"status": "blocked", "reason": "customer_not_found"}
    customer = dict(customer_row)
    if customer.get("excluded") or customer.get("merged_into"):
        return {"status": "blocked", "reason": "customer_not_actionable"}
    if customer.get("status") in {"暂停", "无效联系人", "不再开发"}:
        return {"status": "blocked", "reason": "customer_stopped"}

    if channel == "email":
        if (
            str(contact.get("verify_result") or "") != "通过"
            or int(contact.get("email_mx") or 0) != 1
            or bool(contact.get("is_do_not_send"))
        ):
            return {"status": "blocked", "reason": "email_not_strictly_verified"}
    else:
        if bool(contact.get("is_do_not_send")) or not wa_evidence:
            return {"status": "blocked", "reason": "whatsapp_not_strictly_accepted"}

    timing = AWS._safe_send_time(customer, channel)
    if not timing.get("send_at_beijing"):
        return {"status": "blocked", "reason": timing.get("note") or "missing_safe_send_time"}

    approval_budget = ABS.check(conn, channel,customer_id=source_task["customer_id"])
    if not approval_budget["allowed"]:
        return {
            "status": "approval_cap_reached",
            "reason": "approval_cap_reached",
            "channel": channel,
            "approval_budget": approval_budget,
        }

    state = AWS._provider_retry_state(conn, candidate_id, None)
    conn.commit()
    ai = AWS.IOAI.generate(
        conn, candidate_id, customer, contact, channel, state == "gateway"
    )
    if ai.get("failure_kind")=="provider_quota_wait":
        return {"status":"provider_quota_wait","reason":"provider_quota_wait"}
    if not ai.get("ok"):
        notice = AWS._persist_initial_ai_alert(
            conn, customer, candidate_id, channel, ai
        )
        if ai.get("failure_kind") in {"provider_error", "provider_unavailable"}:
            waiting_id = AWS._ensure_provider_wait_task(
                conn,
                customer["id"],
                candidate_id,
                channel,
                ai.get("blocked") or "Provider failure after Gate recovery",
                ai,
                state,
            )
            return {
                "status": "provider_failure",
                "reason": ai.get("blocked"),
                "waiting_task_id": waiting_id,
                "notification_id": notice.get("id"),
            }
        return {
            "status": "needs_human",
            "reason": ai.get("blocked") or "provider_safety_block",
            "failure_kind": ai.get("failure_kind"),
            "notification_id": notice.get("id"),
        }

    AWS._resolve_initial_ai_alert(conn, candidate_id)
    task_id, task_created = AWS._ensure_task(
        conn,
        customer["id"],
        candidate_id,
        state,
        timing["send_at_beijing"],
        channel,
    )
    if channel == "email":
        draft = AWS._create_email_draft(
            conn, customer, contact, task_id, candidate_id, state, ai
        )
    else:
        draft = AWS._create_wa_draft(
            conn, customer, contact, task_id, candidate_id, state, ai
        )
    outbox_id = draft.get("outbox_id")
    if not outbox_id:
        if draft.get("blocked") == "approval_cap_reached":
            return {
                "status": "approval_cap_reached",
                "reason": "approval_cap_reached",
                "channel": channel,
                "task_id": task_id,
                "approval_budget": draft.get("approval_budget"),
            }
        return {
            "status": "blocked",
            "reason": draft.get("blocked") or "draft_not_created",
            "task_id": task_id,
        }
    _assert_awaiting_approval(conn, outbox_id, channel)
    conn.execute(
        """UPDATE tasks
           SET processing_state='awaiting_approval',updated_at=?
           WHERE id=? AND status='open'""",
        (now_str(), task_id),
    )
    old_status = customer.get("status")
    if old_status != "待审批":
        conn.execute(
            "UPDATE customers SET status='待审批',updated_at=? WHERE id=?",
            (now_str(), customer["id"]),
        )
        SV.log_change(
            conn, "customers", customer["id"], "status",
            old_status, "待审批",
            reason="P4.4 Gate Recovery 已生成待审批草稿；未批准、未排程、未发送",
            actor="gate_recovery",
        )
    return {
        "status": "awaiting_approval",
        "channel": channel,
        "task_id": task_id,
        "task_created": task_created,
        "contact_id": contact["id"],
        "outbox_id": outbox_id,
        "timing": draft.get("timing") or timing,
    }


def _finish_success(
    conn,
    *,
    source_task: dict,
    gate: dict,
    candidate_id: str | None,
    draft: dict,
    evidence: dict,
) -> dict:
    TGS.resolve_gate(
        conn,
        source_task["id"],
        reason=(
            f"P4.4 recovered via {evidence.get('kind')}; "
            f"draft={draft.get('outbox_id')}"
        ),
        actor="gate_recovery",
    )
    if source_task.get("task_type") == "human_review" and candidate_id:
        AWS._clear_initial_human_gate(
            conn,
            source_task["customer_id"],
            candidate_id,
            "Gate Recovery 已恢复并生成 awaiting_approval 草稿",
        )
    elif draft.get("task_id") == source_task["id"]:
        conn.execute(
            """UPDATE tasks
               SET processing_state='awaiting_approval',updated_at=?
               WHERE id=? AND status='open'""",
            (now_str(), source_task["id"]),
        )
    return {
        "ok": True,
        "status": "recovered",
        "gate_id": gate["id"],
        "source_task_id": source_task["id"],
        "candidate_id": candidate_id,
        "evidence": evidence,
        "draft": draft,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _defer_for_approval_capacity(
    conn, task: dict, draft: dict,
) -> dict[str, Any]:
    now = datetime.datetime.now()
    next_check = (
        now + datetime.timedelta(minutes=APPROVAL_CAP_RECHECK_MINUTES)
    ).strftime("%Y-%m-%d %H:%M:%S")
    gate = TGS.current_gate(conn, task["id"])
    if gate:
        conn.execute(
            """UPDATE task_gates
               SET next_check_at=?,last_checked_at=?,last_result=?,updated_at=?
               WHERE id=? AND status='open'""",
            (
                next_check, now_str(), "approval_cap_reached",
                now_str(), gate["id"],
            ),
        )
    conn.execute(
        """UPDATE tasks
           SET processing_state='idle',due_date=?,next_worker_at=?,updated_at=?
           WHERE id=? AND status='open'""",
        (next_check, next_check, now_str(), task["id"]),
    )
    return {
        "ok": True,
        "status": "approval_cap_reached",
        "task_id": task["id"],
        "next_check_at": next_check,
        "approval_budget": draft.get("approval_budget"),
        "attempt_advanced": False,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _defer_external_verification(
    conn, task: dict, *, result: str, minutes: int, details: dict,
) -> dict[str, Any]:
    """Wait for a non-outreach verification result without consuming a recovery attempt."""
    now = datetime.datetime.now()
    next_check = (now + datetime.timedelta(minutes=max(1, int(minutes)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    gate = TGS.current_gate(conn, task["id"])
    if gate:
        conn.execute(
            """UPDATE task_gates
               SET next_check_at=?,last_checked_at=?,last_result=?,updated_at=?
               WHERE id=? AND status='open'""",
            (next_check, now_str(), result, now_str(), gate["id"]),
        )
    conn.execute(
        """UPDATE tasks
           SET processing_state='idle',due_date=?,next_worker_at=?,updated_at=?
           WHERE id=? AND status='open'""",
        (next_check, next_check, now_str(), task["id"]),
    )
    return {
        "ok": True,
        "status": "waiting_external_verification",
        "task_id": task["id"],
        "result": result,
        "details": details,
        "next_check_at": next_check,
        "attempt_advanced": False,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _advance_failure(conn, task: dict, *, result: str, details: dict) -> dict:
    progress = TGS.record_recovery_check(
        conn, task["id"], result=result, actor="gate_recovery"
    )
    recovery = progress.get("recovery") or {}
    next_check = recovery.get("next_check_at")
    finalization = None
    if recovery.get("state") == "exhausted":
        finalization = TGF.finalize_exhausted(
            conn, task["id"], actor="gate_recovery"
        )
    elif next_check:
        conn.execute(
            """UPDATE tasks
               SET processing_state='idle',due_date=?,next_worker_at=?,
                   updated_at=?
               WHERE id=? AND status='open'""",
            (next_check, next_check, now_str(), task["id"]),
        )
    return {
        "ok": True,
        "status": "still_blocked",
        "task_id": task["id"],
        "result": result,
        "details": details,
        "gate_recovery": progress,
        "finalization": finalization,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def execute_one(task_id: str, *, research_fn=None) -> dict[str, Any]:
    conn = get_conn()
    try:
        task = _task(conn, task_id)
        gate = TGS.current_gate(conn, task_id)
        if not gate:
            return {"ok": True, "status": "no_open_gate", "task_id": task_id}
        recovery = TGS.recovery_state(gate)
        if recovery.get("state") == "exhausted":
            finalization = TGF.finalize_exhausted(
                conn, task_id, actor="gate_recovery"
            )
            conn.commit()
            return {
                "ok": True, "status": "exhausted",
                "task_id": task_id,
                "gate": TGS.current_gate(conn, task_id),
                "finalization": finalization,
            }
        if not recovery.get("due"):
            return {
                "ok": True, "status": "not_due",
                "task_id": task_id,
                "next_check_at": recovery.get("next_check_at"),
            }

        gate_type = str(gate.get("gate_type") or "")
        plan = TGRS.build_plan(conn, task_id)
        if gate_type == "provider_failure":
            return {
                "ok": True,
                "status": "delegated_provider_retry",
                "task_id": task_id,
                "reason": "P4.2 provider retry worker owns this Gate",
            }
        if gate_type == "ambiguous_identity":
            out = _advance_failure(
                conn, task,
                result="ambiguous_identity_still_requires_unique_evidence",
                details={"plan": plan},
            )
            conn.commit()
            return out

        candidate_id = _candidate_id(task, gate)
        identity_changes = _sync_identity_from_candidate(
            conn, task["customer_id"], candidate_id
        )
        conn.commit()

        # Existing accepted evidence always wins. Email is preferred unless the
        # Gate/request explicitly requires WhatsApp.
        requested_channel = _requested_channel(task, gate)
        email_contact = (
            None if requested_channel == "whatsapp"
            else _strict_email_contact(conn, task["customer_id"])
        )
        wa_contact, wa_evidence = _strict_whatsapp_contact(
            conn, task["customer_id"]
        )
        chosen = None
        channel = None
        evidence = None
        if email_contact:
            chosen, channel = email_contact, "email"
            evidence = {"kind": "verified_email", "contact_id": chosen["id"]}
        elif wa_contact and requested_channel in {"auto", "whatsapp"}:
            chosen, channel = wa_contact, "whatsapp"
            evidence = {
                "kind": "accepted_whatsapp",
                "contact_id": chosen["id"],
                "wa_evidence": wa_evidence,
            }

        research_result = None
        verify_attempts = []
        wa_lookup = None

        # A recovered contact still needs a candidate context before the real
        # Provider can generate a personalized first-touch draft.
        if chosen and candidate_id:
            draft = _draft_with_contact(
                conn,
                source_task=task,
                gate=gate,
                candidate_id=candidate_id,
                contact=chosen,
                channel=channel,
                wa_evidence=wa_evidence if channel == "whatsapp" else None,
            )
            if draft.get("status") == "awaiting_approval":
                out = _finish_success(
                    conn,
                    source_task=task,
                    gate=gate,
                    candidate_id=candidate_id,
                    draft=draft,
                    evidence=evidence or {"kind": "accepted_existing"},
                )
                conn.commit()
                return out
            if draft.get("status") == "provider_quota_wait":
                conn.commit()
                return {"ok":True,"status":"provider_quota_wait","task_id":task_id,"approved":False,"scheduled":False,"sent":False}
            if draft.get("status") == "approval_cap_reached":
                out = _defer_for_approval_capacity(conn, task, draft)
                conn.commit()
                return out
            if draft.get("status") == "provider_failure":
                TGS.resolve_gate(
                    conn, task_id,
                    reason="contact/channel recovered; transitioned to provider_failure Gate",
                    actor="gate_recovery",
                )
                if task.get("task_type") == "human_review" and candidate_id:
                    AWS._clear_initial_human_gate(
                        conn, task["customer_id"], candidate_id,
                        "联系人/渠道已恢复；后续由 Provider retry Gate 接管",
                    )
                conn.commit()
                return {
                    "ok": True,
                    "status": "transitioned_to_provider_failure",
                    "task_id": task_id,
                    "provider": draft,
                    "approved": False,
                    "scheduled": False,
                    "sent": False,
                }
            if draft.get("status") == "needs_human":
                conn.commit()
                return {
                    "ok": True,
                    "status": "needs_human",
                    "task_id": task_id,
                    "reason": draft.get("reason"),
                    "approved": False,
                    "scheduled": False,
                    "sent": False,
                }

        # Research is bounded and allowed only for the Gate types that P4.3
        # permits to revisit the official company site.
        if gate_type not in {"repeated_research_exhausted", "no_confirmed_whatsapp"}:
            if any(
                sid in plan.get("automatic_ready", [])
                for sid in (
                    "official_website", "contact_page",
                    "team_page", "distributor_page",
                )
            ):
                if conn.in_transaction:
                    conn.commit()
                research_result = _research_official(
                    conn, task["customer_id"], research_fn=research_fn
                )
                verify_attempts = _verify_pending_official_emails(
                    conn, task["customer_id"]
                )
                conn.commit()
                email_contact = (
                    None if requested_channel == "whatsapp"
                    else _strict_email_contact(conn, task["customer_id"])
                )
                if email_contact and candidate_id:
                    draft = _draft_with_contact(
                        conn,
                        source_task=task,
                        gate=gate,
                        candidate_id=candidate_id,
                        contact=email_contact,
                        channel="email",
                    )
                    if draft.get("status") == "awaiting_approval":
                        out = _finish_success(
                            conn,
                            source_task=task,
                            gate=gate,
                            candidate_id=candidate_id,
                            draft=draft,
                            evidence={
                                "kind": "official_research_verified_email",
                                "contact_id": email_contact["id"],
                                "research": research_result,
                                "verification_attempts": verify_attempts,
                            },
                        )
                        conn.commit()
                        return out
                    if draft.get("status") == "provider_quota_wait":
                        conn.commit()
                        return {"ok":True,"status":"provider_quota_wait","task_id":task_id,"approved":False,"scheduled":False,"sent":False}
                    if draft.get("status") == "approval_cap_reached":
                        out = _defer_for_approval_capacity(conn, task, draft)
                        conn.commit()
                        return out
                    if draft.get("status") == "provider_failure":
                        TGS.resolve_gate(
                            conn, task_id,
                            reason="official contact recovered; Provider retry Gate now owns remaining block",
                            actor="gate_recovery",
                        )
                        if task.get("task_type") == "human_review" and candidate_id:
                            AWS._clear_initial_human_gate(
                                conn, task["customer_id"], candidate_id,
                                "官网联系人已恢复；后续由 Provider retry Gate 接管",
                            )
                        conn.commit()
                        return {
                            "ok": True,
                            "status": "transitioned_to_provider_failure",
                            "task_id": task_id,
                            "provider": draft,
                            "approved": False,
                            "scheduled": False,
                            "sent": False,
                        }

        # WA registration lookup is existence-only and never sends a message.
        if gate_type in {"no_confirmed_whatsapp", "no_valid_email", "no_contact"}:
            if "whatsapp_registration" in plan.get("automatic_ready", []):
                if conn.in_transaction:
                    conn.commit()
                wa_lookup = _try_whatsapp_lookup(conn, task["customer_id"])
                conn.commit()
                wa_status = str(wa_lookup.get("status") or "")
                previous_wa_status = str(wa_lookup.get("previous_status") or "")
                if wa_status == "pending":
                    details = {
                        "candidate_id": candidate_id,
                        "wa_lookup": wa_lookup,
                        "automatic_ready": plan.get("automatic_ready") or [],
                    }
                    out = _defer_external_verification(
                        conn, task,
                        result=(
                            f"wa_lookup_retry_after_{previous_wa_status}"
                            if previous_wa_status in {"unavailable", "error"}
                            else "wa_lookup_pending"
                        ),
                        minutes=(
                            WA_LOOKUP_TRANSIENT_RECHECK_HOURS * 60
                            if previous_wa_status in {"unavailable", "error"}
                            else WA_LOOKUP_PENDING_RECHECK_MINUTES
                        ),
                        details=details,
                    )
                    conn.commit()
                    return out
                if wa_status in {"unavailable", "error"}:
                    out = _defer_external_verification(
                        conn, task,
                        result=f"wa_lookup_{wa_status}",
                        minutes=WA_LOOKUP_TRANSIENT_RECHECK_HOURS * 60,
                        details={
                            "candidate_id": candidate_id,
                            "wa_lookup": wa_lookup,
                            "automatic_ready": plan.get("automatic_ready") or [],
                        },
                    )
                    conn.commit()
                    return out
                if wa_lookup.get("status") == "accepted" and candidate_id:
                    draft = _draft_with_contact(
                        conn,
                        source_task=task,
                        gate=gate,
                        candidate_id=candidate_id,
                        contact=wa_lookup["contact"],
                        channel="whatsapp",
                        wa_evidence=wa_lookup.get("evidence"),
                    )
                    if draft.get("status") == "awaiting_approval":
                        out = _finish_success(
                            conn,
                            source_task=task,
                            gate=gate,
                            candidate_id=candidate_id,
                            draft=draft,
                            evidence={
                                "kind": "registered_whatsapp",
                                "contact_id": wa_lookup["contact"]["id"],
                                "wa_evidence": wa_lookup.get("evidence"),
                                "lookup": wa_lookup.get("lookup"),
                            },
                        )
                        conn.commit()
                        return out
                    if draft.get("status") == "provider_quota_wait":
                        conn.commit()
                        return {"ok":True,"status":"provider_quota_wait","task_id":task_id,"approved":False,"scheduled":False,"sent":False}
                    if draft.get("status") == "approval_cap_reached":
                        out = _defer_for_approval_capacity(conn, task, draft)
                        conn.commit()
                        return out

        out = _advance_failure(
            conn,
            task,
            result="recovery_sources_checked_still_blocked",
            details={
                "candidate_id": candidate_id,
                "identity_changes": identity_changes,
                "research": research_result,
                "verification_attempts": verify_attempts,
                "wa_lookup": wa_lookup,
                "automatic_ready": plan.get("automatic_ready") or [],
            },
        )
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def process_batch(limit: int = 5, *, mode: str = "shadow") -> dict[str, Any]:
    mode = str(mode or "shadow").strip().lower()
    if mode not in {"shadow", "execute"}:
        raise ValueError("Gate Recovery mode must be shadow or execute")
    requested = max(1, min(int(limit or 5), 20))
    if mode == "shadow":
        preview = TGRS.preview(due_only=True, limit=requested)
        return {
            "ok": True,
            "mode": "shadow",
            "version": EXECUTOR_VERSION,
            "selected": preview["count"],
            "items": preview["items"],
            "summary": {
                "would_recover": preview["count"],
                "would_approve": 0,
                "would_schedule": 0,
                "would_send": 0,
            },
        }

    if not _PROCESS_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "mode": mode, "selected": 0, "items": []}
    try:
        from outreach_conversion_recovery import gate_candidates
        # Fetch beyond the requested batch so excluded provider/manual gates
        # cannot starve the executable tail.
        import release_drain as DRAIN
        preview = TGRS.preview(due_only=True, limit=1000)
        task_ids = [item["task_id"] for item in gate_candidates(preview)][:requested]
        results = []
        for task_id in task_ids:
            if DRAIN.holding("crm"):
                break
            results.append(execute_one(task_id))
        return {
            "ok": True,
            "busy": False,
            "mode": "execute",
            "version": EXECUTOR_VERSION,
            "selected": len(results),
            "items": results,
            "summary": {
                "recovered": sum(1 for x in results if x.get("status") == "recovered"),
                "still_blocked": sum(1 for x in results if x.get("status") == "still_blocked"),
                "waiting_external_verification": sum(
                    1 for x in results if x.get("status") == "waiting_external_verification"
                ),
                "needs_human": sum(1 for x in results if x.get("status") in {"needs_human", "exhausted"}),
                "would_approve": 0,
                "would_schedule": 0,
                "would_send": 0,
            },
        }
    finally:
        _PROCESS_LOCK.release()
