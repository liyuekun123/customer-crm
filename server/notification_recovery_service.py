"""Deterministic recovery reconciler for persistent CRM notifications.

A notification is resolved only when durable CRM state proves that the issue it
represented has recovered or has been superseded by a safe workflow. Resolution
never deletes notification history and never sends, approves, retries or schedules.
"""
from __future__ import annotations

import os
import re
import threading
from typing import Any

from db import get_conn, now_str
import crm_runtime_control as RUNTIME_CONTROL
import notification_service as NS
import services as SV


_INTERVAL = max(30, int(os.environ.get("NOTIFICATION_RECOVERY_INTERVAL", "60")))
_ENABLED = os.environ.get("NOTIFICATION_RECOVERY_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
_stop = threading.Event()
_thread: threading.Thread | None = None


def _row(conn, sql: str, args=()) -> dict[str, Any] | None:
    hit = conn.execute(sql, args).fetchone()
    return dict(hit) if hit else None


def _task_recovery_outbox(
    conn, bounce_id: str, fallback_contact_id: str | None,
) -> dict[str, Any] | None:
    task = _row(
        conn,
        """SELECT * FROM tasks
           WHERE note LIKE ?
             AND (task_type='bounce_recovery' OR action LIKE '退信恢复:%')
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (f"%来源退信：{bounce_id}%",),
    )
    if not task:
        return None
    email = _row(
        conn,
        """SELECT id,status,contact_id,to_addr,created_at
           FROM email_outbox WHERE task_id=?
             AND status IN ('awaiting_approval','approved','scheduled','sending',
                            'sent','sent_archive_failed')
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (task["id"],),
    )
    if email and fallback_contact_id and email.get("contact_id") == fallback_contact_id:
        return {
            "task_id": task["id"], "channel": "email",
            "outbox_id": email["id"], "status": email["status"],
            "contact_id": email.get("contact_id"),
        }
    wa = _row(
        conn,
        """SELECT id,status,contact_id,phone_e164,created_at
           FROM whatsapp_outbox WHERE task_id=?
             AND status IN ('awaiting_approval','approved','scheduled','sending',
                            'awaiting_confirmation','sent')
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (task["id"],),
    )
    if wa and fallback_contact_id and wa.get("contact_id") == fallback_contact_id:
        return {
            "task_id": task["id"], "channel": "whatsapp",
            "outbox_id": wa["id"], "status": wa["status"],
            "contact_id": wa.get("contact_id"),
        }
    return None


def _ai_recovered(conn, key: str) -> tuple[bool, str, dict[str, Any]]:
    if key.startswith("email-ai-reply:"):
        inbound_id = key.split(":", 1)[1]
        row = _row(
            conn,
            """SELECT id,status,reply_outbox_id,updated_at
               FROM email_reply_analysis
               WHERE inbound_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (inbound_id,),
        )
        ok = bool(row and row.get("status") in {"analyzed", "needs_review"})
        return ok, "email_reply_ai_recovered" if ok else "email_reply_ai_not_recovered", row or {}

    if key.startswith("whatsapp-reply-ai:"):
        event_id = key.split(":", 1)[1]
        row = _row(
            conn,
            """SELECT id,status,reply_outbox_id,updated_at
               FROM whatsapp_reply_assist
               WHERE event_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (event_id,),
        )
        ok = bool(row and row.get("status") in {"analyzed", "needs_review"})
        return ok, "whatsapp_reply_ai_recovered" if ok else "whatsapp_reply_ai_not_recovered", row or {}

    if key.startswith("email-followup-ai:"):
        task_id = key.split(":", 1)[1]
        row = _row(
            conn,
            """SELECT id,status,outbox_id,updated_at
               FROM email_followup_generation
               WHERE task_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (task_id,),
        )
        ok = bool(row and row.get("status") in {"generated", "needs_review"})
        return ok, "email_followup_ai_recovered" if ok else "email_followup_ai_not_recovered", row or {}

    if key.startswith("bounce-recovery-wa-ai:"):
        task_id = key.split(":", 1)[1]
        row = _row(
            conn,
            """SELECT id,status,ai_provider,ai_model,updated_at
               FROM whatsapp_outbox
               WHERE task_id=? AND ai_provider IS NOT NULL
               ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (task_id,),
        )
        ok = bool(row)
        return ok, "bounce_recovery_wa_ai_recovered" if ok else "bounce_recovery_wa_ai_not_recovered", row or {}

    if key.startswith("agent-initial-ai:"):
        candidate_id = key.split(":", 1)[1]
        task = _row(
            conn,
            """SELECT id,status,updated_at FROM tasks
               WHERE note LIKE ?
               ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (f"%agent_source=prospect:{candidate_id}:initial%",),
        )
        evidence: dict[str, Any] = {"candidate_id": candidate_id}
        if task:
            evidence["task"] = task
            email = _row(
                conn,
                """SELECT id,status,ai_provider,ai_model,updated_at FROM email_outbox
                   WHERE task_id=? AND ai_provider IS NOT NULL
                   ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (task["id"],),
            )
            wa = _row(
                conn,
                """SELECT id,status,ai_provider,ai_model,updated_at FROM whatsapp_outbox
                   WHERE task_id=? AND ai_provider IS NOT NULL
                   ORDER BY updated_at DESC,id DESC LIMIT 1""",
                (task["id"],),
            )
            evidence["outbox"] = email or wa
        ok = bool(evidence.get("outbox"))
        return ok, "initial_ai_recovered" if ok else "initial_ai_not_recovered", evidence

    return False, "unsupported_ai_notification", {}


def evaluate_notification(conn, notice: dict[str, Any]) -> dict[str, Any]:
    kind = str(notice.get("kind") or "")
    key = str(notice.get("dedupe_key") or "")
    result = {
        "notification_id": notice.get("id"),
        "kind": kind,
        "dedupe_key": key,
        "should_resolve": False,
        "reason": "no_deterministic_recovery_rule",
        "evidence": {},
    }

    if kind in {"agent_ai_failure", "agent_ai_safety_block"}:
        ok, reason, evidence = _ai_recovered(conn, key)
        result.update(should_resolve=ok, reason=reason, evidence=evidence)
        return result

    if kind == "bounce_recovery_gate" and key.startswith("task-worker-bounce-recovery:"):
        task_id = key.split(":", 1)[1]
        task = _row(
            conn,
            "SELECT id,status,processing_state,auto_policy,is_send,updated_at FROM tasks WHERE id=?",
            (task_id,),
        )
        if not task:
            result.update(reason="bounce_recovery_task_missing")
            return result
        ready = (
            task.get("processing_state") != "needs_human"
            and task.get("auto_policy") in {"prepare_email", "prepare_whatsapp", "prepare_referral"}
            and bool(task.get("is_send"))
        )
        result.update(
            should_resolve=bool(ready),
            reason="bounce_recovery_gate_released" if ready else "bounce_recovery_gate_still_active",
            evidence=task,
        )
        return result

    if kind == "email_bounce_unparsed":
        m = re.match(r"^email-bounce-unparsed:(.*?):(\d+):(\d+)$", key)
        if not m:
            result.update(reason="unparsed_notice_key_unrecognized")
            return result
        folder, uidvalidity, uid = m.groups()
        retry = _row(
            conn,
            """SELECT id,state,final_classification,final_rule_version,updated_at
               FROM email_bounce_unparsed
               WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=?""",
            (folder, int(uidvalidity), int(uid)),
        )
        if not retry:
            # Legacy notices without a durable retry row are intentionally kept.
            result.update(reason="legacy_unparsed_notice_without_recovery_state")
            return result
        classification = str(retry.get("final_classification") or "")
        recovered = classification in {"permanent", "temporary", "unrelated"}
        result.update(
            should_resolve=recovered,
            reason=(
                f"unparsed_finalized_{classification}"
                if recovered else
                "unparsed_still_pending_or_unknown"
            ),
            evidence=retry,
        )
        return result

    if kind in {"email_bounce", "email_bounce_unmatched"}:
        bounce_id = str(notice.get("bounce_id") or "")
        if not bounce_id and key.startswith("email-bounce:"):
            bounce_id = key.split(":", 1)[1]
        bounce = _row(
            conn,
            """SELECT id,recipient,outbox_id,customer_id,contact_id,fallback_contact_id,
                      match_status,updated_at
               FROM email_bounces WHERE id=?""",
            (bounce_id,),
        )
        if not bounce:
            result.update(reason="bounce_record_missing")
            return result
        recovery = _task_recovery_outbox(
            conn, bounce_id, str(bounce.get("fallback_contact_id") or "") or None,
        )
        recovered = bool(recovery)
        result.update(
            should_resolve=recovered,
            reason="bounce_recovery_outbox_prepared" if recovered else "bounce_recovery_not_completed",
            evidence={"bounce": bounce, "recovery": recovery},
        )
        return result

    if kind == "stale_reply_draft":
        m = re.match(r"^stale-reply-draft:(Email|WhatsApp):([^:]+):", key)
        if m:
            channel, outbox_id = m.groups()
            table = "email_outbox" if channel == "Email" else "whatsapp_outbox"
            row = _row(
                conn, f"SELECT id,status,needs_attention,updated_at FROM {table} WHERE id=?",
                (outbox_id,),
            )
            resolved = bool(row and row.get("status") == "cancelled" and int(row.get("needs_attention") or 0) == 0)
            result.update(
                should_resolve=resolved,
                reason="stale_draft_cancelled" if resolved else "stale_draft_not_confirmed_cancelled",
                evidence=row or {},
            )
            return result
        if key.startswith("wa-stale-cancel-failed:"):
            outbox_id = key.split(":", 1)[1]
            row = _row(
                conn,
                "SELECT id,status,needs_attention,updated_at FROM whatsapp_outbox WHERE id=?",
                (outbox_id,),
            )
            resolved = bool(row and row.get("status") == "cancelled" and int(row.get("needs_attention") or 0) == 0)
            result.update(
                should_resolve=resolved,
                reason="wa_cancel_confirmed" if resolved else "wa_cancel_still_unconfirmed",
                evidence=row or {},
            )
            return result

    if kind == "whatsapp_cancel_failed" and key.startswith("wa-manual-cancel-failed:"):
        outbox_id = key.split(":", 1)[1]
        row = _row(
            conn,
            "SELECT id,status,needs_attention,updated_at FROM whatsapp_outbox WHERE id=?",
            (outbox_id,),
        )
        resolved = bool(row and row.get("status") == "cancelled" and int(row.get("needs_attention") or 0) == 0)
        result.update(
            should_resolve=resolved,
            reason="wa_manual_cancel_confirmed" if resolved else "wa_manual_cancel_still_failed",
            evidence=row or {},
        )
        return result

    if kind == "email_delivery":
        outbox_id = str(notice.get("outbox_id") or "")
        row = _row(
            conn,
            """SELECT id,status,needs_attention,delivery_status,smtp_status,archive_status,
                      crm_event_id,sent_at,updated_at
               FROM email_outbox WHERE id=?""",
            (outbox_id,),
        )
        unresolved_delivery = {
            "partial_smtp_refusal", "partial_bounce", "bounced",
        }
        recovered = bool(
            row
            and int(row.get("needs_attention") or 0) == 0
            and str(row.get("delivery_status") or "") not in unresolved_delivery
            and str(row.get("status") or "") in {"sent", "sent_archive_failed", "cancelled"}
        )
        result.update(
            should_resolve=recovered,
            reason="email_delivery_state_confirmed" if recovered else "email_delivery_issue_still_active",
            evidence=row or {},
        )
        return result

    # WhatsApp unmatched/ambiguous identity is not persisted as crm_notifications.
    # Its Attention Center visibility is derived directly from whatsapp_inbound
    # match_status, so matched rows disappear without a notification mutation.
    if kind in {"whatsapp_identity", "whatsapp_unmatched"}:
        inbound_id = ""
        if key.startswith("whatsapp-identity:"):
            inbound_id = key.split(":", 1)[1]
        elif key.startswith("whatsapp-unmatched:"):
            inbound_id = key.split(":", 1)[1]
        row = _row(
            conn,
            "SELECT id,match_status,event_id,customer_id,contact_id,updated_at FROM whatsapp_inbound WHERE id=?",
            (inbound_id,),
        )
        recovered = bool(row and row.get("match_status") in {"matched", "imported"} and row.get("customer_id"))
        result.update(
            should_resolve=recovered,
            reason="whatsapp_identity_matched" if recovered else "whatsapp_identity_not_matched",
            evidence=row or {},
        )
        return result

    return result


def plan(conn, *, limit: int = 500) -> dict[str, Any]:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM crm_notifications
               WHERE is_resolved=0
               ORDER BY updated_at,id LIMIT ?""",
            (max(1, min(int(limit or 500), 2000)),),
        )
    ]
    items = [evaluate_notification(conn, row) for row in rows]
    return {
        "checked": len(items),
        "resolvable": sum(1 for x in items if x["should_resolve"]),
        "keep_open": sum(1 for x in items if not x["should_resolve"]),
        "items": items,
    }


def reconcile(*, dry_run: bool = False, limit: int = 500) -> dict[str, Any]:
    conn = get_conn()
    try:
        preview = plan(conn, limit=limit)
        resolved = []
        if not dry_run:
            for item in preview["items"]:
                if not item["should_resolve"]:
                    continue
                key = item["dedupe_key"]
                if NS.resolve_notification(conn, key):
                    SV.log_change(
                        conn,
                        "crm_notifications",
                        str(item["notification_id"]),
                        "is_resolved",
                        0,
                        1,
                        reason=f"P3.5 自动恢复收口：{item['reason']}",
                        actor="notification_recovery",
                    )
                    resolved.append({
                        "notification_id": item["notification_id"],
                        "dedupe_key": key,
                        "reason": item["reason"],
                    })
            conn.commit()
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            **preview,
            "resolved": resolved,
            "resolved_count": len(resolved),
        }
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        if not RUNTIME_CONTROL.automation_enabled():
            continue
        try:
            DRAIN.run("crm",reconcile,dry_run=False, limit=500)
        except Exception as exc:
            print("[notification-recovery]", exc)


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(
        target=_loop,
        name="crm-notification-recovery",
        daemon=True,
    )
    _thread.start()


def stop() -> None:
    _stop.set()
