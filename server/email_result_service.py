"""Apply Email MCP delivery results to CRM business records.

Items 4-5: consume durable Email MCP results, verify external_id ownership, and apply the
result exactly once to CRM business records. Inbound mail remains out of scope.
"""
from __future__ import annotations

import json
import os
from email.utils import getaddresses
from typing import Any

from db import IdGen, now_str
from importers import common as C
import search as S
import services as SV
import task_completion_service as TCS
import inbound_reply_task_service as IRT
import email_outbox_service as EOS
import notification_service as NS
import p1_retry_lifecycle as P1RL
import opportunity_signal_service as OSS
import commercial_progress_projector as CPP


_TERMINAL = {"sent", "sent_archive_failed", "failed", "cancelled", "delivery_unconfirmed"}
_BUSINESS_SENT = {"sent", "sent_archive_failed"}


def _project_commercial_event(conn, event_id: str | None) -> dict[str, Any] | None:
    if not event_id:
        return None
    conn.execute("SAVEPOINT commercial_progress_projection")
    try:
        out = CPP.project_event(conn, event_id, actor="email_result_projector")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return out
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT commercial_progress_projection")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return {"ok": False, "event_id": event_id, "error": str(exc)}


def _attachments(row: dict) -> list[str]:
    try:
        value = json.loads(row.get("attachments_json") or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(x) for x in value] if isinstance(value, list) else []


def _email_status_after_send(conn, customer_id: str) -> str | None:
    row = conn.execute("SELECT status FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row:
        return None
    current = row["status"]
    if current == "已发WhatsApp":
        return "已双渠道发送"
    if current in {"待背调", "背调中", "背调完成，待发送确认", "待审批", "待开发"}:
        return "已发邮件"
    # Never regress replied/quote/stopped customers.
    return None


def _event_type(conn, customer_id: str) -> str:
    n = conn.execute(
        "SELECT COUNT(*) FROM events WHERE customer_id=? AND channel='email' AND direction='out'",
        (customer_id,),
    ).fetchone()[0]
    return "首轮开发" if not n else "跟进"


def _touch_without_task(conn, row: dict, *, sent_at: str, event_id: str,
                        update_status: str | None,
                        reason: str = "Email MCP 确认邮件已发送",
                        actor: str = "system") -> None:
    customer = conn.execute(
        "SELECT status,first_touch_at,last_touch_at FROM customers WHERE id=?",
        (row["customer_id"],),
    ).fetchone()
    if not customer:
        return
    first = customer["first_touch_at"] or sent_at
    last = max([x for x in (customer["last_touch_at"], sent_at) if x])
    if update_status:
        conn.execute(
            "UPDATE customers SET status=?,first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
            (update_status, first, last, now_str(), row["customer_id"]),
        )
        if customer["status"] != update_status:
            SV.log_change(
                conn, "customers", row["customer_id"], "status",
                customer["status"], update_status,
                reason=reason, actor=actor,
            )
    else:
        conn.execute(
            "UPDATE customers SET first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
            (first, last, now_str(), row["customer_id"]),
        )


def _ensure_outbound_event(conn, row: dict, result: dict[str, Any],
                           *, sent_at: str,
                           source: str = "Email MCP 自动回写",
                           actor: str = "system",
                           outcome_override: str | None = None) -> dict[str, Any]:
    """Create/reuse the outbound event and complete a linked task if present."""
    if row.get("crm_event_id"):
        hit = conn.execute("SELECT 1 FROM events WHERE id=?", (row["crm_event_id"],)).fetchone()
        if hit:
            return {"event_id": row["crm_event_id"], "next_task_id": None, "task_completed": False}

    status_after = _email_status_after_send(conn, row["customer_id"])
    event_type = _event_type(conn, row["customer_id"])
    message_id = result.get("smtp_message_id") or row.get("smtp_message_id")
    outcome = outcome_override or (
        "SMTP 已发送；Sent 归档失败，需人工处理"
        if result.get("status") == "sent_archive_failed"
        else "Email MCP 确认发送成功"
    )

    if row.get("task_id"):
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        if task:
            task_result = TCS.complete_send_task(
                conn, row["task_id"],
                create_event=True,
                sent_at=sent_at,
                channel="email",
                event_type=event_type,
                subject=row.get("subject"),
                body=row.get("body_text") or row.get("body_html"),
                contact_id=row.get("contact_id"),
                update_status=status_after,
                message_id=message_id,
                attachments=_attachments(row),
                outcome=outcome,
                source=source,
                actor=actor,
            )
            return {
                "event_id": task_result.get("event_id"),
                "next_task_id": task_result.get("next_task_id"),
                "task_completed": True,
            }

    eid = C.add_event(
        conn, IdGen(conn, "events", "EVT"), row["customer_id"],
        channel="email", direction="out", event_type=event_type,
        occurred_at_bj=sent_at, subject=row.get("subject"),
        body=row.get("body_text") or row.get("body_html"),
        attachments=_attachments(row), outcome=outcome,
        source=source, contact_id=row.get("contact_id"),
        message_id=message_id,
    )
    if eid:
        S.index_events(conn, [eid])
        _touch_without_task(
            conn, row, sent_at=sent_at, event_id=eid, update_status=status_after,
            reason=outcome, actor=actor,
        )
    else:
        # Existing source_hash match: recover its id rather than creating a duplicate.
        recipient = None
        if row.get("contact_id"):
            contact = conn.execute(
                "SELECT email,whatsapp,phone FROM contacts WHERE id=?", (row["contact_id"],)
            ).fetchone()
            if contact:
                recipient = contact["email"] or contact["whatsapp"] or contact["phone"]
        source_hash = C.make_source_hash(
            "email", "out", sent_at, recipient, row.get("subject"),
            row.get("body_text") or row.get("body_html"),
        )
        hit = conn.execute("SELECT id FROM events WHERE source_hash=?", (source_hash,)).fetchone()
        eid = hit["id"] if hit else None
    return {"event_id": eid, "next_task_id": None, "task_completed": False}



def _apply_opportunity_sent_signal(
    conn, row: dict, *, event_id: str | None, sent_at: str | None,
    source_ref_id: str, actor: str = "system",
) -> dict[str, Any]:
    return OSS.on_outbound_sent(
        conn,
        task_id=row.get("task_id"),
        customer_id=row["customer_id"],
        event_id=event_id,
        sent_at=sent_at,
        channel="email",
        source_ref_id=source_ref_id,
        reply_to_inbound_id=row.get("reply_to_inbound_id"),
        actor=actor,
    )


def apply_p1_authoritative_sent(
    conn, email_id: str, result: dict[str, Any], *,
    actor: str = "system",
) -> dict[str, Any]:
    """Repair a terminal Email state only from authoritative sent evidence.

    This is intentionally narrower than apply_email_result(): it exists for P1
    state-conflict recovery where CRM may already say failed but Email MCP proves
    SMTP acceptance. It never dispatches.
    """
    raw = conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
    if not raw:
        raise KeyError(email_id)
    row = dict(raw)

    external_id = str(result.get("external_id") or "").strip()
    if external_id and external_id != email_id:
        raise ValueError(
            f"Email MCP external_id mismatch: expected {email_id!r}, got {external_id!r}"
        )
    returned_hash = str(result.get("request_hash") or "").strip()
    expected_hashes = {
        str(row.get("content_hash") or EOS.compute_content_hash(row)),
        str(row.get("approved_content_hash") or ""),
    } - {""}
    if returned_hash and expected_hashes and returned_hash not in expected_hashes:
        raise ValueError("Email MCP request_hash mismatch in P1 authoritative sent repair")

    recipient_results = result.get("recipient_results")
    if not isinstance(recipient_results, list):
        try:
            recipient_results = json.loads(row.get("recipient_results_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            recipient_results = []
    accepted = [
        x for x in recipient_results
        if isinstance(x, dict) and str(x.get("status") or "").lower() == "accepted"
    ]
    refused = [
        x for x in recipient_results
        if isinstance(x, dict) and str(x.get("status") or "").lower() == "refused"
    ]
    remote_status = str(result.get("status") or "").lower()
    smtp_status = str(result.get("smtp_status") or row.get("smtp_status") or "").lower()
    archive_status = str(result.get("archive_status") or row.get("archive_status") or "").lower()
    strong_sent = bool(
        remote_status in {"sent", "sent_archive_failed"}
        or smtp_status in {"sent", "partial"}
        or archive_status == "archived"
        or accepted
    )
    if not strong_sent:
        raise ValueError("P1 authoritative sent repair requires strong sent evidence")

    status = (
        "sent_archive_failed"
        if remote_status == "sent_archive_failed"
        or (smtp_status in {"sent", "partial"} and archive_status == "failed")
        else "sent"
    )
    sent_at = (
        result.get("sent_at") or row.get("sent_at") or now_str()
    )
    smtp_message_id = result.get("smtp_message_id") or row.get("smtp_message_id")
    partial = bool(refused) or smtp_status == "partial"
    error = None
    if partial:
        error = "部分 SMTP 收件人被拒绝：" + ", ".join(
            str(x.get("address") or "") for x in refused
        )
    elif status == "sent_archive_failed":
        error = result.get("error") or row.get("error") or "Sent 归档失败"

    event_result = _ensure_outbound_event(conn, row, result, sent_at=sent_at)
    reply_result = {"closed": []}
    if event_result.get("event_id"):
        reply_result = IRT.close_reply_review_tasks_after_outbound(
            conn, row["customer_id"],
            outbound_event_id=event_result["event_id"],
            outbound_at_bj=sent_at,
            opportunity_id=IRT.opportunity_id_for_task(conn, row.get("task_id"), customer_id=row["customer_id"]),
            actor=actor,
        )

    attention = 1 if partial or status == "sent_archive_failed" else 0
    delivery_status = "partial_smtp_refusal" if partial else "smtp_accepted_all"
    now = now_str()
    conn.execute(
        """UPDATE email_outbox
           SET status=?,approval_status='approved',sent_at=?,
               smtp_message_id=?,smtp_status=?,archive_status=?,
               error=?,needs_attention=?,delivery_status=?,
               recipient_results_json=?,crm_event_id=?,updated_at=?
           WHERE id=?""",
        (
            status, sent_at, smtp_message_id,
            result.get("smtp_status") or row.get("smtp_status") or "sent",
            result.get("archive_status") or row.get("archive_status")
            or ("failed" if status == "sent_archive_failed" else "archived"),
            error, attention, delivery_status,
            json.dumps(recipient_results, ensure_ascii=False),
            event_result.get("event_id"), now, email_id,
        ),
    )
    if row.get("status") != status:
        SV.log_change(
            conn, "email_outbox", email_id, "status", row.get("status"), status,
            reason=(
                "P1 权威证据确认 Email 已真实发送；修正 CRM 终态冲突，禁止重发"
            ),
            actor=actor,
        )
    if partial:
        NS.upsert_notification(
            conn,
            dedupe_key=f"email-smtp-partial:{email_id}",
            kind="email_delivery",
            severity="error",
            title=f"Email 部分投递失败：{email_id}",
            body=error or "部分 SMTP 收件人被拒绝；禁止整封自动重发。",
            customer_id=row.get("customer_id"),
            outbox_id=email_id,
        )
    opportunity_signal = _apply_opportunity_sent_signal(
        conn, row,
        event_id=event_result.get("event_id"),
        sent_at=sent_at,
        source_ref_id=email_id,
        actor=actor,
    )
    commercial_projection = _project_commercial_event(conn, event_result.get("event_id"))
    return {
        "changed": row.get("status") != status,
        "status": status,
        "event_id": event_result.get("event_id"),
        "needs_attention": bool(attention),
        "reply_tasks_closed": reply_result.get("closed", []),
        "authoritative_p1_repair": True,
        "opportunity_signal": opportunity_signal,
        "commercial_projection": commercial_projection,
    }


def _archive_address_set(value) -> set[str]:
    values=value if isinstance(value,(list,tuple,set)) else [value]
    return {
        address.strip().lower()
        for _,address in getaddresses([str(x) for x in values if x])
        if address.strip()
    }


def apply_archive_recovery_result(conn, email_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """Reconcile a previously SMTP-accepted message only after exact Sent verification."""
    raw = conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
    if not raw:
        raise KeyError(email_id)
    row = dict(raw)
    if str(result.get("external_id") or "").strip() != email_id:
        raise ValueError("Email MCP external_id mismatch during archive recovery")
    if (result.get("status") != "sent" or result.get("smtp_status") != "sent"
            or result.get("archive_status") != "archived"):
        raise ValueError("Remote mailbox has not confirmed a completed Sent archive")
    if row.get("status") not in {"sent_archive_failed", "sent"} or row.get("smtp_status") != "sent":
        raise ValueError("CRM row is not an already SMTP-accepted email")
    message_id=str(row.get("smtp_message_id") or "")
    if not message_id or str(result.get("smtp_message_id") or "") != message_id:
        raise ValueError("Archive recovery Message-ID differs from the original send")
    returned_hash=str(result.get("request_hash") or "").strip()
    expected_hash=str(row.get("content_hash") or EOS.compute_content_hash(row))
    approved_hash=str(row.get("approved_content_hash") or "").strip()
    if not returned_hash or returned_hash not in {expected_hash,approved_hash}:
        raise ValueError("Archive recovery request_hash missing or differs from the approved CRM snapshot")
    verification=result.get("archive_verification")
    if not isinstance(verification,dict):
        raise ValueError("Exact Sent folder verification is required before archive recovery")
    folder=str(verification.get("folder") or "")
    uid=str(verification.get("uid") or "")
    if (folder!="Sent" or not uid.isdigit()
            or int(verification.get("matches") or 0)!=1
            or str(verification.get("message_id") or "")!=message_id):
        raise ValueError("Sent verification must contain one exact Message-ID and UID")
    expected_sender=str(os.environ.get("CRM_MAILBOX_ID") or "").strip().lower()
    if not expected_sender or expected_sender not in _archive_address_set(verification.get("from")):
        raise ValueError("Verified Sent sender does not equal the configured Alex mailbox")
    if not _archive_address_set(row.get("to_addr")).issubset(
            _archive_address_set(verification.get("to"))):
        raise ValueError("Verified Sent recipients differ from the CRM recipient snapshot")
    if not _archive_address_set(row.get("cc")).issubset(
            _archive_address_set(verification.get("cc"))):
        raise ValueError("Verified Sent CC differs from the CRM CC snapshot")
    if str(verification.get("subject") or "")!=str(row.get("subject") or ""):
        raise ValueError("Verified Sent subject differs from the approved CRM snapshot")
    if row.get("in_reply_to") and str(verification.get("in_reply_to") or "")!=str(row.get("in_reply_to")):
        raise ValueError("Verified Sent In-Reply-To differs from the approved CRM snapshot")
    try:
        references=json.loads(row.get("references_json") or "[]")
    except (TypeError,ValueError):
        raise ValueError("CRM References snapshot is invalid")
    actual_refs=str(verification.get("references") or "")
    if any(str(ref).strip() not in actual_refs for ref in references):
        raise ValueError("Verified Sent References differ from the approved CRM snapshot")
    if (row.get("status")=="sent" and row.get("archive_status")=="archived"
            and row.get("imap_folder")==folder and str(row.get("imap_uid") or "")==uid):
        return {"changed":False,"status":"sent","archive_status":"archived",
                "already_applied":True,"imap_folder":folder,"imap_uid":uid}
    now=now_str()
    conn.execute(
        """UPDATE email_outbox SET status='sent',archive_status='archived',
               imap_folder=?,imap_uid=?,error=NULL,needs_attention=0,updated_at=?
           WHERE id=? AND status IN ('sent_archive_failed','sent')
             AND smtp_status='sent' AND smtp_message_id=?""",
        (folder,uid,now,email_id,message_id),
    )
    SV.log_change(conn,"email_outbox",email_id,"status",row.get("status"),"sent",
        reason=f"原始 SMTP Message-ID 已在 Sent/{uid} 精确核实，补档成功；未重发邮件",actor="system")
    SV.log_change(conn,"email_outbox",email_id,"archive_status",row.get("archive_status"),"archived",
        reason=f"Sent 文件夹精确匹配 Message-ID，UID={uid}",actor="system")
    if row.get("imap_folder")!=folder:
        SV.log_change(conn,"email_outbox",email_id,"imap_folder",row.get("imap_folder"),folder,
            reason="Sent archive verification",actor="system")
    if str(row.get("imap_uid") or "")!=uid:
        SV.log_change(conn,"email_outbox",email_id,"imap_uid",row.get("imap_uid"),uid,
            reason="Sent archive verification",actor="system")
    return {"changed":True,"status":"sent","archive_status":"archived",
            "business_send_replayed":False,"event_id":row.get("crm_event_id"),
            "imap_folder":folder,"imap_uid":uid}


def apply_email_result(conn, email_id: str, result: dict[str, Any], *, _verified_accepted_archive=None) -> dict[str, Any]:
    """Apply one Email MCP result. Safe to repeat for the same CRM outbox row."""
    raw = conn.execute("SELECT * FROM email_outbox WHERE id=?", (email_id,)).fetchone()
    if not raw:
        raise KeyError(email_id)
    row = dict(raw)
    external_id = str(result.get("external_id") or "").strip()
    if external_id and external_id != email_id:
        raise ValueError(f"Email MCP external_id mismatch: expected {email_id!r}, got {external_id!r}")
    returned_hash = str(result.get("request_hash") or "").strip()
    expected_hash = str(row.get("content_hash") or EOS.compute_content_hash(row))
    approved_hash = str(row.get("approved_content_hash") or "").strip()
    # Backward compatibility for jobs approved/enqueued before thread metadata became
    # part of content_hash.  Email MCP keeps the immutable hash it actually accepted.
    # Accept that legacy hash only when it is exactly the recorded approved snapshot;
    # arbitrary mismatches still fail closed.
    legacy_approved_job = bool(
        returned_hash
        and returned_hash != expected_hash
        and approved_hash
        and returned_hash == approved_hash
        and row.get("email_mcp_msgid")
        and row.get("status") in {"scheduled", "sending", "sent", "sent_archive_failed"}
    )
    if returned_hash and returned_hash != expected_hash and not legacy_approved_job:
        raise ValueError(
            f"Email MCP request_hash mismatch for {email_id}: expected {expected_hash}, got {returned_hash}"
        )

    mcp_msgid = str(result.get("msgid") or "").strip() or None
    if mcp_msgid and mcp_msgid != row.get("email_mcp_msgid"):
        conn.execute(
            "UPDATE email_outbox SET email_mcp_msgid=?, updated_at=? WHERE id=?",
            (mcp_msgid, now_str(), email_id),
        )
        SV.log_change(
            conn, "email_outbox", email_id, "email_mcp_msgid",
            row.get("email_mcp_msgid"), mcp_msgid,
            reason="按 external_id 同步 Email MCP durable msgid", actor="system",
        )
        row["email_mcp_msgid"] = mcp_msgid
    status = str(result.get("status") or "").strip()

    if status in {"pending", "scheduled"}:
        target = "scheduled"
        if row.get("status") not in _TERMINAL:
            now = now_str()
            first_scheduled_at = row.get("scheduled_at") or now
            # An explicitly approved "send now" may defer only when the SMTP
            # login/connect failed *before* MAIL FROM. The same immutable
            # external_id is retried by Email MCP's durable scheduler.
            # Preserve this state in the UI instead of presenting the old
            # (already elapsed) planned time as if it were a normal schedule.
            presend_retry = (
                result.get("action") == "pre_send_deferred"
                or (result.get("mode") == "immediate"
                    and str(result.get("error") or "").startswith(
                        "SMTP pre-send unavailable;"))
            )
            retry_at = str(result.get("next_attempt_at") or "").strip()
            retry_note = (
                "SMTP 发送前连接中断；已安全转入原编号持久化重试队列"
                + (f"，下次尝试约 {retry_at}（北京时间）" if retry_at else "")
                + "。目前尚未发送。"
            ) if presend_retry else None
            conn.execute(
                """UPDATE email_outbox
                   SET status=?, scheduled_at=COALESCE(scheduled_at,?),
                       error=?, delivery_status=?,needs_attention=0, updated_at=?
                   WHERE id=?""",
                (target, first_scheduled_at,retry_note,
                 "smtp_presend_retry_pending" if presend_retry else row.get("delivery_status"),
                 now, email_id),
            )
            if not row.get("scheduled_at"):
                SV.log_change(
                    conn, "email_outbox", email_id, "scheduled_at",
                    row.get("scheduled_at"), first_scheduled_at,
                    reason="Email MCP durable job confirmed scheduled", actor="system",
                )
        return {"changed": row.get("status") != target, "terminal": False, "status": target}

    if status == "sending":
        if row.get("status") not in _TERMINAL:
            conn.execute(
                "UPDATE email_outbox SET status='sending', error=NULL, needs_attention=0, updated_at=? WHERE id=?",
                (now_str(), email_id),
            )
        return {"changed": row.get("status") != "sending", "terminal": False, "status": "sending"}

    if status not in _TERMINAL:
        raise ValueError(f"unsupported Email MCP result status: {status!r}")

    # Narrow exception for the local IMAP-only recovery worker. Never allow
    # an ambiguous SMTP claim or a remote receipt alone to reopen a terminal.
    recover_accepted = (
        isinstance(_verified_accepted_archive, dict)
        and row.get("status") == "delivery_unconfirmed"
        and row.get("smtp_status") == "accepted"
        and row.get("delivery_status") == "smtp_accepted_archive_unverified"
        and not row.get("crm_event_id") and not row.get("sent_at")
        and not row.get("smtp_message_id")
        and result.get("status") == "sent"
        and result.get("smtp_status") == "sent"
        and result.get("archive_status") == "archived"
        and result.get("smtp_message_id") == row.get("email_mcp_msgid")
        == _verified_accepted_archive.get("message_id")
        and _verified_accepted_archive.get("smtp_reinvoked") is False
        and str(_verified_accepted_archive.get("uid") or "").isdigit()
        and bool(_verified_accepted_archive.get("mime_sha256"))
        and EOS.approval_valid(row)
    )
    # Repeated polling of an already-applied terminal state must not duplicate events/tasks.
    if row.get("status") in _TERMINAL and not recover_accepted:
        if row.get("status") == status:
            p1 = P1RL.apply_final_result(
                conn, source_kind="email", source_ref_id=email_id, status=status,
                event_id=row.get("crm_event_id"), evidence=result.get("error") or result.get("smtp_status"),
            )
            opportunity_signal = None
            commercial_projection = None
            if status in _BUSINESS_SENT:
                opportunity_signal = _apply_opportunity_sent_signal(
                    conn, row,
                    event_id=row.get("crm_event_id"),
                    sent_at=row.get("sent_at") or result.get("sent_at"),
                    source_ref_id=email_id,
                    actor="system",
                )
                commercial_projection = _project_commercial_event(conn, row.get("crm_event_id"))
            return {
                "changed": False, "terminal": True, "status": status,
                "event_id": row.get("crm_event_id"), "already_applied": True,
                "p1_retry": p1,
                "opportunity_signal": opportunity_signal,
                "commercial_projection": commercial_projection,
            }
        # Do not rewrite one terminal result into a different terminal result automatically.
        return {
            "changed": False, "terminal": True, "status": row.get("status"),
            "event_id": row.get("crm_event_id"), "conflict": status,
        }

    now = now_str()
    smtp_message_id = result.get("smtp_message_id") or row.get("smtp_message_id")
    sent_at = result.get("sent_at") or (now if status in _BUSINESS_SENT else None)
    recipient_results = result.get("recipient_results")
    if not isinstance(recipient_results, list):
        recipient_results = []
    recipient_results_json = json.dumps(recipient_results, ensure_ascii=False)
    refused = [x for x in recipient_results if str(x.get("status") or "").lower() == "refused"]

    if status == "failed":
        error = result.get("error") or "Email MCP reported failed"
        conn.execute(
            """UPDATE email_outbox SET
                   status='failed', smtp_message_id=?, smtp_status=?,
                   archive_status=?, error=?, needs_attention=1, updated_at=?
               WHERE id=?""",
            (
                smtp_message_id,
                result.get("smtp_status") or "failed",
                result.get("archive_status") or "not_attempted",
                error, now, email_id,
            ),
        )
        SV.log_change(
            conn, "email_outbox", email_id, "status", row.get("status"), "failed",
            reason=error, actor="system",
        )
        p1 = P1RL.apply_final_result(
            conn, source_kind="email", source_ref_id=email_id, status="failed",
            event_id=None, evidence=error,
        )
        return {
            "changed": True, "terminal": True, "status": "failed",
            "event_id": None, "task_completed": False, "needs_attention": True,
            "p1_retry": p1,
        }

    if status == "cancelled":
        conn.execute(
            """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
               approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
               error=NULL,needs_attention=0,updated_at=? WHERE id=?""",
            (now, email_id),
        )
        NS.resolve_notifications_by_prefix(conn, f"stale-reply-draft:Email:{email_id}:")
        reconcile = {"closed": False}
        if row.get("task_id"):
            reconcile = IRT.reconcile_conditional_no_reply_task_after_dispatch_cancelled(
                conn, row["task_id"], actor="system",
            )
        p1 = P1RL.apply_final_result(
            conn, source_kind="email", source_ref_id=email_id, status="cancelled",
            event_id=None, evidence=result.get("error"),
        )
        return {
            "changed": True, "terminal": True, "status": "cancelled",
            "invalidated_followup_task_closed": bool(reconcile.get("closed")),
            "p1_retry": p1,
        }

    archive_status = (
        result.get("archive_status")
        or ("failed" if status == "sent_archive_failed" else "archived")
    )
    partial_refusal = bool(refused) or str(result.get("smtp_status") or "").lower() == "partial"
    error = result.get("error") if status == "sent_archive_failed" else None
    if partial_refusal:
        error = "部分 SMTP 收件人被拒绝：" + ", ".join(str(x.get("address") or "") for x in refused)
    attention = 1 if status == "sent_archive_failed" or partial_refusal else 0
    delivery_status = "partial_smtp_refusal" if partial_refusal else "smtp_accepted_all"

    event_result = _ensure_outbound_event(conn, row, result, sent_at=sent_at)
    reply_task_result = {"closed": [], "skippedNoTimestamp": False}
    if event_result.get("event_id"):
        reply_task_result = IRT.close_reply_review_tasks_after_outbound(
            conn, row["customer_id"], outbound_event_id=event_result["event_id"],
            outbound_at_bj=sent_at,
            opportunity_id=IRT.opportunity_id_for_task(conn, row.get("task_id"), customer_id=row["customer_id"]),
            actor="system",
        )
    conn.execute(
        """UPDATE email_outbox SET
               status=?, approval_status='approved', sent_at=?, smtp_message_id=?, smtp_status=?,
               archive_status=?, error=?, needs_attention=?, delivery_status=?,
               recipient_results_json=?, crm_event_id=?, updated_at=?
           WHERE id=?""",
        (
            status, sent_at, smtp_message_id, result.get("smtp_status") or "sent",
            archive_status, error, attention,
            delivery_status, recipient_results_json, event_result.get("event_id"), now, email_id,
        ),
    )
    if partial_refusal:
        NS.upsert_notification(
            conn,
            dedupe_key=f"email-smtp-partial:{email_id}",
            kind="email_delivery",
            severity="error",
            title=f"Email 部分投递失败：{email_id}",
            body=error or "部分 SMTP 收件人被拒绝；禁止整封自动重发。",
            customer_id=row.get("customer_id"),
            outbox_id=email_id,
        )
    SV.log_change(
        conn, "email_outbox", email_id, "status", row.get("status"), status,
        reason=(
            "SMTP 已发送但 Sent 归档失败；禁止自动重发"
            if status == "sent_archive_failed"
            else "Email MCP 确认发送成功并自动回写 CRM"
        ),
        actor="system",
    )
    if smtp_message_id and smtp_message_id != row.get("smtp_message_id"):
        SV.log_change(
            conn, "email_outbox", email_id, "smtp_message_id",
            row.get("smtp_message_id"), smtp_message_id,
            reason="保存 Email MCP 返回的 RFC Message-ID", actor="system",
        )
    p1 = P1RL.apply_final_result(
        conn, source_kind="email", source_ref_id=email_id, status=status,
        event_id=event_result.get("event_id"), evidence=error or result.get("smtp_status"),
    )
    opportunity_signal = _apply_opportunity_sent_signal(
        conn, row,
        event_id=event_result.get("event_id"),
        sent_at=sent_at,
        source_ref_id=email_id,
        actor="system",
    )
    commercial_projection = _project_commercial_event(conn, event_result.get("event_id"))
    return {
        "changed": True,
        "terminal": True,
        "status": status,
        "event_id": event_result.get("event_id"),
        "task_completed": event_result.get("task_completed"),
        "next_task_id": event_result.get("next_task_id"),
        "needs_attention": bool(attention),
        "reply_tasks_closed": reply_task_result.get("closed", []),
        "p1_retry": p1,
        "opportunity_signal": opportunity_signal,
        "commercial_projection": commercial_projection,
    }
