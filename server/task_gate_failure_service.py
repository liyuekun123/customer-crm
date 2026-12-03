"""P4.5 exhausted Gate finalization.

An exhausted Gate is a temporary development pause, not a permanent rejection.
This service may pause an active customer and schedule a manual low-frequency
review, but it never approves, schedules, sends, or starts new research.
"""
from __future__ import annotations

import datetime
from typing import Any

from db import get_conn, now_str
import email_bounce_service as EBS
import notification_service as NS
import services as SV
import task_gate_service as TGS

FINALIZATION_VERSION = "gate-finalization-v1"
MANUAL_REVIEW_DAYS = 90
HARD_STOP_STATUSES = {"不再开发", "无效联系人"}


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _fmt(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _strict_email_contact(conn, customer_id: str) -> dict | None:
    row = conn.execute(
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
                    id
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return dict(row) if row else None


def _reactivation_evidence(conn, gate: dict, external_evidence: dict | None = None) -> dict[str, Any]:
    customer = conn.execute(
        "SELECT * FROM customers WHERE id=?", (gate["customer_id"],)
    ).fetchone()
    if not customer:
        return {"available": False, "reason": "customer_not_found"}
    customer = dict(customer)
    gate_type = str(gate.get("gate_type") or "")

    if gate_type == "no_timezone":
        zone = SV.tz_for(customer.get("country"), customer.get("tz"))
        return {
            "available": bool(zone),
            "kind": "authoritative_timezone" if zone else None,
            "timezone": zone,
            "reason": "timezone_available" if zone else "timezone_still_missing",
        }

    if gate_type in {
        "no_valid_email", "no_contact", "repeated_research_exhausted",
        "website_unavailable",
    }:
        email = _strict_email_contact(conn, gate["customer_id"])
        if email:
            return {
                "available": True,
                "kind": "verified_email",
                "contact_id": email["id"],
                "email": email.get("email"),
            }
        wa = EBS.select_accepted_whatsapp_candidate(
            conn, gate["customer_id"]
        )
        if wa.get("contact"):
            return {
                "available": True,
                "kind": "accepted_whatsapp",
                "contact_id": wa["contact"]["id"],
                "whatsapp": wa["contact"].get("whatsapp"),
                "evidence": wa.get("evidence"),
            }
        return {
            "available": False,
            "reason": "no_new_verified_channel",
        }

    if gate_type == "no_confirmed_whatsapp":
        wa = EBS.select_accepted_whatsapp_candidate(
            conn, gate["customer_id"]
        )
        if wa.get("contact"):
            return {
                "available": True,
                "kind": "accepted_whatsapp",
                "contact_id": wa["contact"]["id"],
                "whatsapp": wa["contact"].get("whatsapp"),
                "evidence": wa.get("evidence"),
            }
        return {
            "available": False,
            "reason": "whatsapp_still_unconfirmed",
        }

    if gate_type == "provider_failure":
        ext = external_evidence or {}
        if str(ext.get("kind") or "") == "provider_recovered":
            return {
                "available": True,
                "kind": "provider_recovered",
                "ref": ext.get("ref"),
                "reason": "explicit_provider_recovery_evidence",
                "requires_real_retry_after_reactivation": True,
            }
        return {
            "available": False,
            "reason": "real_provider_probe_required",
            "manual_or_provider_probe": True,
        }

    return {
        "available": False,
        "reason": "manual_identity_or_business_review_required",
    }


def finalization_state(gate: dict) -> dict[str, Any]:
    recovery = TGS.recovery_state(gate)
    return {
        "exhausted": recovery.get("state") == "exhausted",
        "finalized": bool(gate.get("finalized_at")),
        "final_disposition": gate.get("final_disposition"),
        "last_research_at": gate.get("last_research_at") or gate.get("last_recovery_at"),
        "next_retry_at": gate.get("next_retry_at"),
        "attempt_count": int(gate.get("attempt_count") or 0),
        "max_attempts": int(gate.get("max_attempts") or TGS.RECOVERY_MAX_ATTEMPTS),
    }


def finalize_exhausted(
    conn,
    task_id: str,
    *,
    actor: str = "gate_recovery",
) -> dict[str, Any]:
    gate = TGS.current_gate(conn, task_id)
    if not gate:
        raise TGS.GateError(f"open gate not found for task: {task_id}")
    recovery = TGS.recovery_state(gate)
    if recovery.get("state") != "exhausted":
        return {
            "finalized": False,
            "reason": "gate_not_exhausted",
            "gate": gate,
        }
    if gate.get("finalized_at"):
        return {
            "finalized": False,
            "reason": "already_finalized",
            "gate": gate,
            "state": finalization_state(gate),
        }

    task = conn.execute(
        "SELECT * FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    customer = conn.execute(
        "SELECT * FROM customers WHERE id=?", (gate["customer_id"],)
    ).fetchone()
    if not task or not customer:
        raise TGS.GateError("task/customer missing during Gate finalization")
    task = dict(task)
    customer = dict(customer)

    anchor = (
        _parse_dt(gate.get("last_recovery_at"))
        or _parse_dt(gate.get("exhausted_at"))
        or datetime.datetime.now()
    )
    last_research_at = _fmt(anchor)
    next_retry_at = _fmt(anchor + datetime.timedelta(days=MANUAL_REVIEW_DAYS))
    now = now_str()

    old_status = str(customer.get("status") or "")
    hard_stop = bool(customer.get("excluded") or customer.get("merged_into"))
    hard_stop = hard_stop or old_status in HARD_STOP_STATUSES
    disposition = "hard_stop_unchanged" if hard_stop else "paused_manual_review"
    business_reason = str((gate.get("evidence") or {}).get("reason") or "").strip()
    last_result = str(gate.get("last_result") or "").strip()
    recovery_hint = str(
        gate.get("recovery_hint")
        or TGS.RECOVERY_HINTS.get(str(gate.get("gate_type") or ""), "")
    ).strip()

    if not hard_stop and old_status != "暂停":
        conn.execute(
            "UPDATE customers SET status='暂停',updated_at=? WHERE id=?",
            (now, customer["id"]),
        )
        SV.log_change(
            conn, "customers", customer["id"], "status",
            old_status, "暂停",
            reason=(
                "P4.5 Gate Recovery 已完成3次仍无可用证据；"
                "仅暂停自动开发，90天后人工低频复核，不等于不再开发"
            ),
            actor=actor,
        )

    conn.execute(
        """UPDATE tasks
           SET processing_state='needs_human',due_date=NULL,next_worker_at=NULL,
               updated_at=?
           WHERE id=? AND status='open'""",
        (now, task_id),
    )
    conn.execute(
        """UPDATE task_gates
           SET last_research_at=?,next_retry_at=?,finalized_at=?,
               final_disposition=?,paused_from_status=?,updated_at=?
           WHERE id=? AND status='open'""",
        (
            last_research_at,
            None if hard_stop else next_retry_at,
            now,
            disposition,
            old_status or None,
            now,
            gate["id"],
        ),
    )
    SV.log_change(
        conn, "task_gates", gate["id"], "final_disposition",
        gate.get("final_disposition"), disposition,
        reason=(
            f"P4.5 exhausted finalization；attempt={gate.get('attempt_count')}/"
            f"{gate.get('max_attempts') or TGS.RECOVERY_MAX_ATTEMPTS}；"
            f"last_research_at={last_research_at}；"
            + (
                f"manual next_retry_at={next_retry_at}"
                if not hard_stop else "existing hard stop preserved"
            )
        ),
        actor=actor,
    )
    notice = NS.upsert_notification(
        conn,
        dedupe_key=f"gate-recovery-exhausted:{task_id}",
        kind="gate_recovery_exhausted",
        severity="warning",
        title="Gate Recovery 已耗尽，客户转人工低频复核",
        body=(
            f"客户：{customer.get('name') or customer['id']}；"
            f"Gate：{gate.get('gate_type')}；"
            f"已完成 {gate.get('attempt_count') or 0}/{gate.get('max_attempts') or TGS.RECOVERY_MAX_ATTEMPTS} 次 Recovery。"
            + (f" 业务阻塞：{business_reason}。" if business_reason else "")
            + (f" 最后自动恢复结果：{last_result}。" if last_result else "")
            + (f" 人工复核建议：{recovery_hint}" if recovery_hint else "")
            + (
                f" 客户已暂时暂停自动开发，人工复核时间：{next_retry_at}。"
                if not hard_stop
                else " 客户原本已有更强的停止状态，未覆盖。"
            )
            + " 不会自动批准、排程或发送。"
        ),
        customer_id=customer["id"],
    )
    updated = TGS.current_gate(conn, task_id)
    return {
        "finalized": True,
        "reason": disposition,
        "task_id": task_id,
        "customer_id": customer["id"],
        "customer_status_before": old_status,
        "customer_status_after": (
            old_status if hard_stop else "暂停"
        ),
        "gate": updated,
        "notification_id": notice.get("id"),
        "last_research_at": last_research_at,
        "next_retry_at": None if hard_stop else next_retry_at,
        "automatic_retry": False,
        "business_reason": business_reason or None,
        "last_recovery_result": last_result or None,
        "recovery_hint": recovery_hint or None,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def preview(*, limit: int = 200) -> dict[str, Any]:
    conn = get_conn()
    try:
        rows = [
            TGS._decode(r) for r in conn.execute(
                """SELECT g.*
                   FROM task_gates g
                   WHERE g.status='open' AND g.attempt_count>=g.max_attempts
                   ORDER BY COALESCE(g.exhausted_at,g.updated_at),g.id
                   LIMIT ?""",
                (max(1, min(int(limit or 200), 1000)),),
            )
        ]
        items = []
        for gate in rows:
            customer = conn.execute(
                "SELECT id,name,status,excluded,merged_into FROM customers WHERE id=?",
                (gate["customer_id"],),
            ).fetchone()
            customer = dict(customer) if customer else {}
            anchor = (
                _parse_dt(gate.get("last_recovery_at"))
                or _parse_dt(gate.get("exhausted_at"))
            )
            proposed = (
                _fmt(anchor + datetime.timedelta(days=MANUAL_REVIEW_DAYS))
                if anchor else None
            )
            items.append({
                "gate_id": gate["id"],
                "task_id": gate["task_id"],
                "customer_id": gate["customer_id"],
                "customer_name": customer.get("name"),
                "customer_status": customer.get("status"),
                "gate_type": gate["gate_type"],
                "attempt_count": gate.get("attempt_count"),
                "max_attempts": gate.get("max_attempts"),
                "last_research_at": (
                    gate.get("last_research_at")
                    or gate.get("last_recovery_at")
                ),
                "next_retry_at": gate.get("next_retry_at") or proposed,
                "finalized_at": gate.get("finalized_at"),
                "final_disposition": gate.get("final_disposition"),
                "would_pause": (
                    not customer.get("excluded")
                    and not customer.get("merged_into")
                    and customer.get("status") not in HARD_STOP_STATUSES
                    and customer.get("status") != "暂停"
                ),
                "automatic_retry": False,
                "reactivation": _reactivation_evidence(conn, gate),
            })
        return {
            "version": FINALIZATION_VERSION,
            "manual_review_days": MANUAL_REVIEW_DAYS,
            "count": len(items),
            "items": items,
        }
    finally:
        conn.close()


def process_batch(limit: int = 20, *, mode: str = "shadow") -> dict[str, Any]:
    mode = str(mode or "shadow").strip().lower()
    if mode not in {"shadow", "execute"}:
        raise ValueError("Gate finalization mode must be shadow or execute")
    plan = preview(limit=limit)
    if mode == "shadow":
        return {
            "ok": True,
            "mode": "shadow",
            **plan,
            "summary": {
                "would_finalize": sum(
                    1 for x in plan["items"] if not x.get("finalized_at")
                ),
                "would_pause": sum(
                    1 for x in plan["items"] if x.get("would_pause")
                ),
                "would_approve": 0,
                "would_schedule": 0,
                "would_send": 0,
            },
        }

    results = []
    conn = get_conn()
    try:
        for item in plan["items"][: max(1, min(int(limit or 20), 100))]:
            result = finalize_exhausted(
                conn, item["task_id"], actor="gate_recovery"
            )
            results.append(result)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "ok": True,
        "mode": "execute",
        "version": FINALIZATION_VERSION,
        "selected": len(results),
        "items": results,
        "summary": {
            "finalized": sum(1 for x in results if x.get("finalized")),
            "already_finalized": sum(
                1 for x in results if x.get("reason") == "already_finalized"
            ),
            "would_approve": 0,
            "would_schedule": 0,
            "would_send": 0,
        },
    }


def reactivate_if_new_evidence(
    conn,
    task_id: str,
    *,
    actor: str = "gate_recovery",
    external_evidence: dict | None = None,
) -> dict[str, Any]:
    gate = TGS.current_gate(conn, task_id)
    if not gate:
        raise TGS.GateError(f"open gate not found for task: {task_id}")
    if not gate.get("finalized_at"):
        return {
            "reactivated": False,
            "reason": "gate_not_finalized",
            "gate": gate,
        }
    evidence = _reactivation_evidence(conn, gate, external_evidence)
    if not evidence.get("available"):
        return {
            "reactivated": False,
            "reason": evidence.get("reason") or "no_new_evidence",
            "evidence": evidence,
            "gate": gate,
        }

    customer = conn.execute(
        "SELECT * FROM customers WHERE id=?", (gate["customer_id"],)
    ).fetchone()
    task = conn.execute(
        "SELECT * FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not customer or not task:
        raise TGS.GateError("task/customer missing during Gate reactivation")
    customer = dict(customer)
    old_gate_id = gate["id"]
    old_type = gate["gate_type"]
    previous_status = str(gate.get("paused_from_status") or "").strip()
    restore = previous_status
    if not restore or restore in {"暂停", *HARD_STOP_STATUSES}:
        restore = "跟进中"

    TGS.resolve_gate(
        conn,
        task_id,
        reason=f"P4.5 new evidence reactivation: {evidence.get('kind')}",
        actor=actor,
    )
    conn.execute(
        """UPDATE task_gates
           SET final_disposition='reactivated_new_evidence',updated_at=?
           WHERE id=?""",
        (now_str(), old_gate_id),
    )
    if (
        customer.get("status") == "暂停"
        and not customer.get("excluded")
        and not customer.get("merged_into")
    ):
        conn.execute(
            "UPDATE customers SET status=?,updated_at=? WHERE id=?",
            (restore, now_str(), customer["id"]),
        )
        SV.log_change(
            conn, "customers", customer["id"], "status",
            "暂停", restore,
            reason=(
                f"P4.5 检测到新 Recovery 证据 {evidence.get('kind')}；"
                "恢复为可继续评估状态，不代表发送授权"
            ),
            actor=actor,
        )

    new_gate = TGS.upsert_gate(
        conn,
        task_id=task_id,
        gate_type=old_type,
        gate_source="p4.5_new_evidence",
        evidence={
            "reactivated_from_gate_id": old_gate_id,
            "new_evidence": evidence,
        },
        actor=actor,
    )
    conn.execute(
        """UPDATE tasks
           SET processing_state='needs_human',due_date=NULL,next_worker_at=NULL,
               updated_at=?
           WHERE id=? AND status='open'""",
        (now_str(), task_id),
    )
    NS.resolve_notification(
        conn, f"gate-recovery-exhausted:{task_id}"
    )
    return {
        "reactivated": True,
        "reason": "new_evidence_available",
        "evidence": evidence,
        "old_gate_id": old_gate_id,
        "new_gate": new_gate,
        "customer_status": restore if customer.get("status") == "暂停" else customer.get("status"),
        "approved": False,
        "scheduled": False,
        "sent": False,
    }
