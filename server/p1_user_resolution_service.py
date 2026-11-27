"""Explicit human resolution for P1 send-state uncertainty.

This service is deliberately narrow:
- confirmed sent: reconcile CRM to a sent state without dispatching anything;
- confirmed not sent: record the human conclusion only, so existing P1 retry-review
  gates can decide whether a controlled retry is eligible.

It never approves, schedules, retries, cancels, or sends.
"""
from __future__ import annotations

import datetime
import json
from typing import Any

from db import get_conn, now_str
import services as SV
import p1_verification_service as P1VS
import p1_retry_lifecycle as P1RL
import attention_task_sync as ATS
import email_result_service as ERS
import whatsapp_result_sync as WRS


class P1UserResolutionError(ValueError):
    pass


def _task_context(conn, task_id: str) -> tuple[dict, str, str]:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise P1UserResolutionError("P1 task not found")
    task = dict(row)
    try:
        issue_key = P1VS._task_issue(task)
        source_kind, source_ref = P1VS._source(issue_key)
    except P1VS.VerificationError as exc:
        raise P1UserResolutionError(str(exc)) from exc
    if source_kind not in {"email", "whatsapp"}:
        raise P1UserResolutionError("只有 Email / WhatsApp P1 发送异常支持用户确认")
    return task, source_kind, source_ref


def _normalize_sent_at(value: str | None) -> str:
    raw = str(value or "").strip().replace("T", " ")
    if not raw:
        raise P1UserResolutionError("确认已发送必须填写实际发送时间")
    try:
        dt = datetime.datetime.fromisoformat(raw[:19])
    except ValueError as exc:
        raise P1UserResolutionError("发送时间格式无效，请使用 YYYY-MM-DD HH:MM") from exc
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _email_local_sent_evidence(row: dict) -> list[str]:
    evidence = []
    status = str(row.get("status") or "").lower()
    smtp = str(row.get("smtp_status") or "").lower()
    archive = str(row.get("archive_status") or "").lower()
    if row.get("crm_event_id"):
        evidence.append(f"crm_event:{row['crm_event_id']}")
    if row.get("sent_at"):
        evidence.append("crm_sent_at")
    if status in {"sent", "sent_archive_failed"}:
        evidence.append(f"crm_status:{status}")
    if smtp in {"sent", "partial"}:
        evidence.append(f"smtp_status:{smtp}")
    if archive == "archived":
        evidence.append("sent_mailbox:archived")
    try:
        recipients = json.loads(row.get("recipient_results_json") or "[]")
    except Exception:
        recipients = []
    for item in recipients if isinstance(recipients, list) else []:
        if isinstance(item, dict) and str(item.get("status") or "").lower() == "accepted":
            evidence.append(f"recipient_accepted:{item.get('address') or ''}")
    return evidence


def _wa_local_sent_evidence(row: dict) -> list[str]:
    evidence = []
    if row.get("sent_event_id"):
        evidence.append(f"crm_event:{row['sent_event_id']}")
    if str(row.get("status") or "").lower() == "sent":
        evidence.append("crm_status:sent")
    if str(row.get("extension_status") or "").lower() == "sent":
        evidence.append("extension_status:sent")
    return evidence


def _latest_user_confirmation(conn, task_id: str, outcome: str) -> dict | None:
    hist = P1VS.history(conn, task_id)
    if not hist:
        return None
    latest = hist[0]
    evidence = latest.get("evidence") if isinstance(latest.get("evidence"), dict) else {}
    expected = "confirmed_sent" if outcome == "sent" else "confirmed_not_sent"
    if (
        latest.get("conclusion") == expected
        and evidence.get("source") == "p1_user_confirmation"
        and evidence.get("outcome") == outcome
    ):
        return latest
    return None


def _record_not_sent(
    conn, task: dict, source_kind: str, source_ref: str, *,
    note: str | None, actor: str,
) -> dict[str, Any]:
    if task.get("status") != "open":
        raise P1UserResolutionError("P1 已不是 open；请刷新当前状态")

    if source_kind == "email":
        raw = conn.execute("SELECT * FROM email_outbox WHERE id=?", (source_ref,)).fetchone()
        if not raw:
            raise P1UserResolutionError("email_outbox not found")
        row = dict(raw)
        sent_evidence = _email_local_sent_evidence(row)
        transport = {
            "crm_status": row.get("status"),
            "email_mcp_msgid": row.get("email_mcp_msgid"),
            "smtp_message_id": row.get("smtp_message_id"),
            "smtp_status": row.get("smtp_status"),
            "archive_status": row.get("archive_status"),
        }
        kwargs = {
            "email_mcp_state": None,
            "smtp_status": row.get("smtp_status"),
            "message_id": row.get("smtp_message_id"),
        }
    else:
        raw = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (source_ref,)).fetchone()
        if not raw:
            raise P1UserResolutionError("whatsapp_outbox not found")
        row = dict(raw)
        sent_evidence = _wa_local_sent_evidence(row)
        transport = {
            "crm_status": row.get("status"),
            "bridge_task_id": row.get("bridge_task_id"),
            "extension_task_id": row.get("extension_task_id"),
            "extension_status": row.get("extension_status"),
        }
        kwargs = {
            "bridge_state": None,
            "extension_status": row.get("extension_status"),
        }

    if sent_evidence:
        raise P1UserResolutionError(
            "CRM 已存在发送成功证据，不能确认未发送；请改为确认已发送或继续核验"
        )

    existing = _latest_user_confirmation(conn, task["id"], "not_sent")
    if existing:
        return {
            "verification": existing,
            "already_confirmed": True,
            "disposition": P1VS.disposition(conn, task["id"]),
        }

    evidence = {
        "source": "p1_user_confirmation",
        "outcome": "not_sent",
        "user_confirmed": True,
        "transport_snapshot": transport,
    }
    try:
        item = P1VS.record(
            conn, task["id"],
            conclusion="confirmed_not_sent",
            evidence=evidence,
            note=note or "用户人工核对后确认本次未发送",
            checked_by=actor,
            **kwargs,
        )
    except P1VS.VerificationError as exc:
        raise P1UserResolutionError(str(exc)) from exc

    # Intentionally do not mutate/cancel/retry the outbox here. The existing
    # disposition + provenance gates decide if one controlled retry is safe.
    return {
        "verification": item,
        "already_confirmed": False,
        "disposition": P1VS.disposition(conn, task["id"]),
    }


def _resolve_email_sent(
    conn, task: dict, source_ref: str, *,
    sent_at: str, note: str | None, actor: str,
) -> dict[str, Any]:
    raw = conn.execute("SELECT * FROM email_outbox WHERE id=?", (source_ref,)).fetchone()
    if not raw:
        raise P1UserResolutionError("email_outbox not found")
    row = dict(raw)

    if row.get("crm_event_id") and str(row.get("status") or "").lower() in {"sent", "sent_archive_failed"}:
        existing = _latest_user_confirmation(conn, task["id"], "sent")
        return {
            "status": row.get("status"),
            "event_id": row.get("crm_event_id"),
            "verification": existing,
            "already_confirmed": True,
        }

    result = {
        "status": "sent",
        "smtp_message_id": row.get("smtp_message_id"),
    }
    event_result = ERS._ensure_outbound_event(
        conn, row, result,
        sent_at=sent_at,
        source="P1 用户确认 Email 已发送回写",
        actor=actor,
        outcome_override=(
            "用户人工核对后确认 Email 已真实发送"
            + (f"；备注：{note}" if note else "")
        ),
    )
    event_id = event_result.get("event_id")
    if not event_id:
        raise P1UserResolutionError("无法创建或恢复 Email outbound event，保持 P1 未收口")

    now = now_str()
    old_status = row.get("status")
    conn.execute(
        """UPDATE email_outbox
           SET status='sent',sent_at=?,crm_event_id=?,needs_attention=0,
               delivery_status=COALESCE(delivery_status,'manual_confirmed_sent'),
               updated_at=?
           WHERE id=?""",
        (sent_at, event_id, now, source_ref),
    )
    if old_status != "sent":
        SV.log_change(
            conn, "email_outbox", source_ref, "status", old_status, "sent",
            reason=(
                "P1 用户人工确认 Email 已真实发送；未触发任何 SMTP 重发"
                + (f"；备注：{note}" if note else "")
            ),
            actor=actor,
        )

    evidence = {
        "source": "p1_user_confirmation",
        "outcome": "sent",
        "user_confirmed": True,
        "manual_sent_at": sent_at,
        "transport_snapshot": {
            "previous_status": old_status,
            "email_mcp_msgid": row.get("email_mcp_msgid"),
            "smtp_message_id": row.get("smtp_message_id"),
            "smtp_status": row.get("smtp_status"),
            "archive_status": row.get("archive_status"),
        },
    }
    try:
        verification = P1VS.record(
            conn, task["id"],
            conclusion="confirmed_sent",
            smtp_status=row.get("smtp_status"),
            message_id=row.get("smtp_message_id"),
            crm_event_id=event_id,
            evidence=evidence,
            note=note or "用户人工核对后确认 Email 已发送",
            checked_by=actor,
        )
    except P1VS.VerificationError as exc:
        raise P1UserResolutionError(str(exc)) from exc

    P1RL.apply_final_result(
        conn,
        source_kind="email",
        source_ref_id=source_ref,
        status="sent",
        event_id=event_id,
        evidence="P1 user confirmed sent",
    )
    ATS.reconcile(conn)
    return {
        "status": "sent",
        "event_id": event_id,
        "verification": verification,
        "already_confirmed": False,
    }


def _resolve_whatsapp_sent(
    conn, task: dict, source_ref: str, *,
    sent_at: str, note: str | None, actor: str,
) -> dict[str, Any]:
    raw = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (source_ref,)).fetchone()
    if not raw:
        raise P1UserResolutionError("whatsapp_outbox not found")
    row = dict(raw)

    if row.get("sent_event_id") and str(row.get("status") or "").lower() == "sent":
        existing = _latest_user_confirmation(conn, task["id"], "sent")
        return {
            "status": "sent",
            "event_id": row.get("sent_event_id"),
            "verification": existing,
            "already_confirmed": True,
        }

    result = WRS._apply_sent_resolution(
        conn, row,
        sent_at=sent_at,
        source="P1 用户确认 WhatsApp 已发送回写",
        reason=(
            "P1 用户人工确认 WhatsApp 已真实发送；未触发任何重发"
            + (f"；备注：{note}" if note else "")
        ),
        actor=actor,
        evidence={
            "source": "p1_user_confirmation",
            "outcome": "sent",
            "user_confirmed": True,
            "manual_sent_at": sent_at,
            "bridge_state": None,
            "extension_status": row.get("extension_status"),
            "transport_snapshot": {
                "previous_status": row.get("status"),
                "bridge_task_id": row.get("bridge_task_id"),
                "extension_task_id": row.get("extension_task_id"),
                "extension_status": row.get("extension_status"),
            },
            "user_note": note or "",
        },
    )
    ATS.reconcile(conn)
    verification = None
    vid = result.get("p1_verification_id")
    if vid:
        try:
            verification = P1VS.get_one(conn, vid)
        except P1VS.VerificationError:
            verification = None
    return {
        "status": "sent",
        "event_id": result.get("sent_event_id"),
        "verification": verification,
        "already_confirmed": False,
    }


def resolve(
    task_id: str, *, outcome: str, sent_at: str | None = None,
    note: str | None = None, actor: str = "web",
) -> dict[str, Any]:
    outcome = str(outcome or "").strip().lower()
    if outcome not in {"sent", "not_sent"}:
        raise P1UserResolutionError("outcome must be sent or not_sent")

    conn = get_conn()
    try:
        task, source_kind, source_ref = _task_context(conn, task_id)

        if outcome == "not_sent":
            result = _record_not_sent(
                conn, task, source_kind, source_ref,
                note=(note or "").strip() or None,
                actor=actor,
            )
            conn.commit()
            return {
                "ok": True,
                "task_id": task_id,
                "source_kind": source_kind,
                "source_ref_id": source_ref,
                "outcome": outcome,
                "outbox_mutated": False,
                "retry_executed": False,
                "send_executed": False,
                **result,
            }

        when = _normalize_sent_at(sent_at)
        if source_kind == "email":
            result = _resolve_email_sent(
                conn, task, source_ref,
                sent_at=when, note=(note or "").strip() or None, actor=actor,
            )
        else:
            result = _resolve_whatsapp_sent(
                conn, task, source_ref,
                sent_at=when, note=(note or "").strip() or None, actor=actor,
            )
        conn.commit()
        return {
            "ok": True,
            "task_id": task_id,
            "source_kind": source_kind,
            "source_ref_id": source_ref,
            "outcome": outcome,
            "outbox_mutated": True,
            "retry_executed": False,
            "send_executed": False,
            **result,
        }
    finally:
        conn.close()
