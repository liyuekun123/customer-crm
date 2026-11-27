"""Read-only P1 evidence probe.

Queries CRM plus the authoritative transport read APIs. It never records a verification,
changes outbox state, retries, cancels, schedules, approves, or sends.
"""
from typing import Any

import email_mcp_client as EMC
import multi_sales_email_dispatch as PERSONAL_EMAIL
import whatsapp_scheduler_client as WSC
import p1_verification_service as P1VS


def _task_and_issue(conn, task_id: str) -> tuple[dict, str, str, str]:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise P1VS.VerificationError("task not found")
    task = dict(row)
    issue_key = P1VS._task_issue(task)
    source_kind, source_ref = P1VS._source(issue_key)
    return task, issue_key, source_kind, source_ref



def _recipient_results(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(x) for x in value if isinstance(x, dict)]
    if isinstance(value, str):
        import json
        try:
            parsed = json.loads(value or "[]")
        except Exception:
            return []
        return [dict(x) for x in parsed if isinstance(x, dict)] if isinstance(parsed, list) else []
    return []


def _accepted_recipients(value: Any) -> list[str]:
    return [
        str(x.get("address") or "")
        for x in _recipient_results(value)
        if str(x.get("status") or "").lower() == "accepted"
    ]


def _delivery_conclusion(
    *, sent_signals: list[str], not_sent_signals: list[str],
    conflict_signals: list[str], cancelled: bool = False,
) -> tuple[str, str]:
    if conflict_signals:
        return "uncertain", "conflict"
    if sent_signals:
        return "confirmed_sent", "confirmed_sent"
    if cancelled:
        return "confirmed_not_sent", "cancel_confirmed"
    if not_sent_signals:
        return "confirmed_not_sent", "confirmed_not_sent"
    return "uncertain", "pending"


def _suggest(*, sent: bool, cancelled: bool, conflict: bool) -> str:
    if conflict:
        return "conflict"
    if sent:
        return "confirmed_sent"
    if cancelled:
        return "cancel_confirmed"
    return "pending"


def probe(conn, task_id: str) -> dict[str, Any]:
    task, issue_key, kind, ref = _task_and_issue(conn, task_id)
    out: dict[str, Any] = {
        "task_id": task_id, "issue_key": issue_key, "source_kind": kind,
        "source_ref_id": ref, "read_only": True, "available": True,
        "transport_error": None, "suggested_conclusion": "pending", "evidence": {},
    }
    if kind == "email":
        row = conn.execute("SELECT * FROM email_outbox WHERE id=?", (ref,)).fetchone()
        if not row:
            raise P1VS.VerificationError("email_outbox not found")
        d = dict(row)
        local_recipients = _recipient_results(d.get("recipient_results_json"))
        local = {
            **{k: d.get(k) for k in (
                "status","needs_attention","email_mcp_msgid","smtp_message_id",
                "smtp_status","archive_status","crm_event_id","sent_at","error",
            )},
            "recipient_results": local_recipients,
        }
        out["evidence"]["crm"] = local

        remote = None
        remote_source = "external_id"
        try:
            remote = PERSONAL_EMAIL.job(conn,d,d["id"])
            if (
                str((remote or {}).get("status") or "").lower() == "not_found"
                and d.get("email_mcp_msgid")
            ):
                remote_source = "legacy_msgid"
                remote = PERSONAL_EMAIL.job(conn,d,d["email_mcp_msgid"])
            out["evidence"]["email_mcp"] = remote
        except EMC.EmailMCPError as exc:
            out["available"] = False
            out["transport_error"] = str(exc)

        remote_state = str((remote or {}).get("status") or "").lower()
        remote_smtp = str((remote or {}).get("smtp_status") or "").lower()
        remote_archive = str((remote or {}).get("archive_status") or "").lower()
        remote_recipients = _recipient_results((remote or {}).get("recipient_results"))
        local_smtp = str(d.get("smtp_status") or "").lower()
        local_archive = str(d.get("archive_status") or "").lower()
        local_status = str(d.get("status") or "").lower()

        conflicts = []
        remote_external = str((remote or {}).get("external_id") or "")
        remote_hash = str((remote or {}).get("request_hash") or "")
        valid_hashes = {
            str(d.get("content_hash") or ""),
            str(d.get("approved_content_hash") or ""),
        } - {""}
        if remote_external and remote_external != d["id"]:
            conflicts.append("email_mcp_external_id_mismatch")
        if remote_hash and valid_hashes and remote_hash not in valid_hashes:
            conflicts.append("email_mcp_request_hash_mismatch")

        sent_signals = []
        if d.get("crm_event_id"): sent_signals.append("crm_event")
        if d.get("sent_at"): sent_signals.append("crm_sent_at")
        if local_status in {"sent","sent_archive_failed"}: sent_signals.append(f"crm_status:{local_status}")
        if local_smtp in {"sent","partial"}: sent_signals.append(f"crm_smtp:{local_smtp}")
        if local_archive == "archived": sent_signals.append("crm_sent_mailbox:archived")
        for address in _accepted_recipients(local_recipients):
            sent_signals.append(f"crm_recipient_accepted:{address}")
        if remote_state in {"sent","sent_archive_failed"}: sent_signals.append(f"mcp_status:{remote_state}")
        if remote_smtp in {"sent","partial"}: sent_signals.append(f"mcp_smtp:{remote_smtp}")
        if remote_archive == "archived": sent_signals.append("mcp_sent_mailbox:archived")
        for address in _accepted_recipients(remote_recipients):
            sent_signals.append(f"mcp_recipient_accepted:{address}")

        remote_cancelled = remote_state in {"cancelled","canceled"}
        not_sent_signals = []
        if (
            remote_state == "failed"
            and remote_smtp not in {"sent","partial"}
            and not _accepted_recipients(remote_recipients)
        ):
            not_sent_signals.append("mcp_terminal_failed_without_acceptance")
        if (
            remote_state == "not_found"
            and remote_source == "external_id"
            and local_status == "failed"
            and not d.get("email_mcp_msgid")
            and not d.get("smtp_message_id")
            and not d.get("sent_at")
            and not d.get("crm_event_id")
        ):
            not_sent_signals.append("mcp_external_id_not_found_and_no_local_dispatch_id")

        if sent_signals and remote_state in {"failed","cancelled","canceled","not_found"}:
            conflicts.append("sent_evidence_conflicts_with_mcp_terminal")
        if sent_signals and local_status == "cancelled":
            conflicts.append("sent_evidence_conflicts_with_crm_cancelled")

        delivery, suggestion = _delivery_conclusion(
            sent_signals=sent_signals,
            not_sent_signals=not_sent_signals,
            conflict_signals=conflicts,
            cancelled=remote_cancelled,
        )
        out.update({
            "email_mcp_state": remote_state or None,
            "smtp_status": (remote or {}).get("smtp_status") or d.get("smtp_status"),
            "message_id": (remote or {}).get("smtp_message_id") or d.get("smtp_message_id"),
            "crm_event_id": d.get("crm_event_id"),
            "recipient_results": remote_recipients or local_recipients,
            "sent_mailbox_status": (remote or {}).get("archive_status") or d.get("archive_status"),
            "remote_source": remote_source,
            "strong_sent_evidence": sent_signals,
            "strong_not_sent_evidence": not_sent_signals,
            "conflict_evidence": conflicts,
            "delivery_conclusion": delivery,
            "suggested_conclusion": suggestion,
        })
        return out

    if kind == "whatsapp":
        row = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (ref,)).fetchone()
        if not row:
            raise P1VS.VerificationError("whatsapp_outbox not found")
        d = dict(row)
        out["evidence"]["crm"] = {
            k: d.get(k) for k in (
                "status","needs_attention","bridge_task_id","bridge_request_hash",
                "extension_task_id","extension_status","sent_event_id","executed_at","error",
            )
        }
        remote = None
        try:
            remote = WSC.task_by_external(d.get("id"))
            out["evidence"]["bridge"] = remote
        except WSC.WhatsAppSchedulerError as exc:
            out["available"] = False
            out["transport_error"] = str(exc)
        bridge_state = str((remote or {}).get("state") or "").lower()
        ext_state = str((remote or {}).get("extension_status") or d.get("extension_status") or "").lower()
        local_status = str(d.get("status") or "").lower()
        local_ext = str(d.get("extension_status") or "").lower()

        conflicts = []
        remote_external = str((remote or {}).get("external_id") or (remote or {}).get("externalId") or "")
        remote_bridge_id = str((remote or {}).get("id") or "")
        remote_hash = str((remote or {}).get("request_hash") or (remote or {}).get("requestHash") or "")
        expected_hash = str(d.get("bridge_request_hash") or d.get("content_hash") or "")
        if remote_external and remote_external != d["id"]:
            conflicts.append("bridge_external_id_mismatch")
        if d.get("bridge_task_id") and remote_bridge_id and remote_bridge_id != str(d.get("bridge_task_id")):
            conflicts.append("bridge_task_id_mismatch")
        if remote_hash and expected_hash and remote_hash != expected_hash:
            conflicts.append("bridge_request_hash_mismatch")

        sent_signals = []
        if d.get("sent_event_id"): sent_signals.append("crm_sent_event")
        if local_status == "sent": sent_signals.append("crm_status:sent")
        if local_ext == "sent": sent_signals.append("crm_extension_status:sent")
        if bridge_state == "sent": sent_signals.append("bridge_state:sent")
        if ext_state == "sent": sent_signals.append("extension_status:sent")

        remote_cancelled = (
            bridge_state in {"cancelled","canceled"}
            or ext_state in {"cancelled","canceled"}
        )
        not_sent_signals = []
        if ext_state in {"failed","missed"}:
            not_sent_signals.append(f"extension_terminal:{ext_state}")
        elif bridge_state in {"failed","missed"}:
            not_sent_signals.append(f"bridge_terminal:{bridge_state}")
        if remote_cancelled:
            not_sent_signals.append("bridge_or_extension_cancelled")

        if sent_signals and (
            bridge_state in {"failed","missed","cancelled","canceled","cancel_failed"}
            or ext_state in {"failed","missed","cancelled","canceled"}
        ):
            conflicts.append("sent_evidence_conflicts_with_terminal_unsent")
        if sent_signals and local_status == "cancelled":
            conflicts.append("sent_evidence_conflicts_with_crm_cancelled")

        delivery, suggestion = _delivery_conclusion(
            sent_signals=sent_signals,
            not_sent_signals=not_sent_signals,
            conflict_signals=conflicts,
            cancelled=remote_cancelled,
        )
        out.update({
            "bridge_state": bridge_state or None,
            "extension_status": ext_state or None,
            "crm_event_id": d.get("sent_event_id"),
            "strong_sent_evidence": sent_signals,
            "strong_not_sent_evidence": not_sent_signals,
            "conflict_evidence": conflicts,
            "delivery_conclusion": delivery,
            "suggested_conclusion": suggestion,
        })
        return out

    # Notification-backed P1 issues have no transport read endpoint of their own.
    n = conn.execute("SELECT * FROM crm_notifications WHERE id=?", (ref,)).fetchone()
    out["evidence"]["crm_notification"] = dict(n) if n else None
    out["available"] = False
    out["transport_error"] = "该 P1 来源是 CRM 通知，需要回到关联 outbox/传输端人工核验"
    return out
