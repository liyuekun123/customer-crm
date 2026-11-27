"""Owner-attested Hostinger delivery evidence for one ambiguous 4193 send.

Two independent stories must be preserved:
* The physical 4193 sender lost the final SMTP 250 response. Its durable
  delivery_unknown queue and diagnostic record NEVER get rewritten.
* The mailbox provider can independently report that it delivered that very
  attempt. With a tightly constrained one-to-one correlation and explicit
  owner attestation, CRM's *business* send record can be corrected.

Never dispatch or retry an email. The general case without provider evidence
must continue to fail closed as delivery_unconfirmed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path

import email_result_service as RESULTS
import services as SV
from db import now_str

VERSION = "hostinger-owner-delivery-reconcile-v1"
ACTOR = "hostinger_owner_log_reconciler"
_ALLOWED_WINDOW_SEC = 75
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class DeliveryEvidenceRefused(ValueError):
    pass


def _date(value):
    try:
        d = dt.datetime.fromisoformat(str(value or "").replace("T", " "))
        if d.tzinfo is not None:
            raise ValueError("timezone offset disallowed")
        return d
    except (TypeError, ValueError) as exc:
        raise DeliveryEvidenceRefused("Delivery time must be Beijing wall-clock") from exc


def _queue_rows(queue_path: Path):
    target = Path(queue_path).resolve()
    if not target.is_file():
        raise DeliveryEvidenceRefused("Durable 4193 queue unavailable")
    with closing(SQLITE.read_only(target,timeout=5)) as queue:
        queue.row_factory = sqlite3.Row
        return [dict(row) for row in queue.execute(
            """SELECT external_id,account_slot,mailbox_account_id,owner_user_id,
                      sender,request_hash,status,send_at_cst,msgid,
                      smtp_message_id,to_addr,cc,last_attempt_at,
                      attempt_count,error,updated_at,sent_at,smtp_status
                 FROM outbox""")]


def _smtp_diagnostic(path: Path, email_id: str, *, allow_legacy=False):
    rows=[]
    if not Path(path).is_file():
        raise DeliveryEvidenceRefused("SMTP diagnostic record unavailable")
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                value=json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(value,dict) and value.get("email_id")==email_id:
                rows.append(value)
    if len(rows)!=1:
        raise DeliveryEvidenceRefused("Expected exactly one original SMTP diagnostic")
    record=rows[0]
    # Historical logs written before SMTP stage instrumentation. Require the
    # original transport-boundary exception, not a guessed DATA/250 phase.
    if (allow_legacy and "smtp_stage" not in record and "smtp_stage_trace" not in record
            and record.get("status")=="smtp_result_ambiguous"
            and record.get("phase")=="after_smtp_boundary"
            and record.get("failure_class")=="transport"
            and record.get("exception_class")=="SMTPServerDisconnected"
            and record.get("smtp_response_code") is None
            and record.get("safe_to_auto_retry") is False
            and type(record.get("mime_bytes")) is int and record["mime_bytes"]>0):
        return {**record,"smtp_stage":"legacy_stage_not_recorded"}
    if (record.get("status")!="smtp_result_ambiguous"
            or record.get("smtp_stage")!="waiting_final_reply"
            or record.get("exception_class")!="SMTPServerDisconnected"
            or record.get("smtp_last_reply_code")!=354
            or record.get("safe_to_auto_retry") is not False):
        raise DeliveryEvidenceRefused("Unrecognized physical SMTP outcome")
    stages=[x.get("stage") for x in record.get("smtp_stage_trace") or []
            if isinstance(x,dict)]
    if "data_upload_started" not in stages or "waiting_final_reply" not in stages:
        raise DeliveryEvidenceRefused("No proof that SMTP reached final DATA reply")
    return record


def reconcile(conn: sqlite3.Connection, *,
              queue_path: Path, diagnostic_path: Path,
              email_id: str, provider: str, provider_result: str,
              sender: str, recipient: str, delivered_at_beijing: str,
              screenshot_sha256: str, owner_attested: bool,
              dry_run: bool = True, allow_legacy: bool = False) -> dict:
    """Validates owner log + one physical attempt; may update CRM, NEVER SMTP.

    Provider dashboard does not expose Message-ID. We therefore require
    owner attestation, immutable CRM+4193 ID/hash/recipient, one matching
    transport attempt, original SMTP phase, near-synchronous timestamps, and
    no other physical job with the same sender/recipient in the entire
    correlation window. The evidence tier is ALWAYS described as correlated,
    never an exact Message-ID proof or observed SMTP 250.
    """
    if (provider!="Hostinger" or provider_result!="delivered"
            or owner_attested is not True
            or not _SHA256.fullmatch(str(screenshot_sha256 or ""))):
        raise DeliveryEvidenceRefused("Owner-attested Hostinger delivered screenshot required")
    row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if row is None:
        raise DeliveryEvidenceRefused("Original CRM email not found")
    mail=dict(row)
    meta=json.loads(mail.get("ai_metadata_json") or "{}")
    if not isinstance(meta,dict):
        raise DeliveryEvidenceRefused("Invalid original metadata")
    prior=meta.get("provider_delivery_reconciliation")
    if prior:
        if (prior.get("version")==VERSION
                and prior.get("screenshot_sha256")==screenshot_sha256):
            return {"ok":True,"changed":False,"id":email_id,
                    "status":mail["status"],"already_reconciled":True}
        raise DeliveryEvidenceRefused("Existing provider evidence conflicts")
    if (mail["status"]!="delivery_unconfirmed"
            or mail.get("approval_status")!="approved"
            or not mail.get("approved_at") or mail.get("sent_at")
            or mail.get("smtp_message_id") or mail.get("crm_event_id")
            or mail.get("approved_content_hash")!=mail.get("content_hash")
            or mail.get("mailbox_account_id")!="mail_alex_lanjing"
            or mail.get("sales_owner_user_id")!="usr_alex"
            or mail.get("transport_job_account_id")!="mail_alex_lanjing"
            or mail.get("smtp_status")!="delivery_unknown"):
        raise DeliveryEvidenceRefused("CRM original is not an immutable Alex ambiguous send")
    if (str(recipient).lower().strip()!=str(mail.get("to_addr") or "").lower().strip()
            or str(sender).lower().strip()!="alex@lanjingchemical.com"
            or mail.get("cc")):
        raise DeliveryEvidenceRefused("Provider sender/recipient mismatch")
    handoff=conn.execute(
        """SELECT * FROM personal_email_handoff_intents
            WHERE email_id=?""",(email_id,)).fetchone()
    if (not handoff or handoff["state"]!="delivery_unknown"
            or handoff["remote_msgid"]!=mail["email_mcp_msgid"]
            or handoff["approved_content_hash"]!=mail["approved_content_hash"]
            or handoff["mailbox_account_id"]!="mail_alex_lanjing"):
        raise DeliveryEvidenceRefused("Signed handoff does not match the original")
    matches=_queue_rows(queue_path)
    originals=[x for x in matches if x["external_id"]==email_id]
    if len(originals)!=1:
        raise DeliveryEvidenceRefused("Expected one durable 4193 queue record")
    physical=originals[0]
    if (physical["mailbox_account_id"]!="mail_alex_lanjing"
            or physical["owner_user_id"]!="usr_alex"
            or physical["sender"].lower()!=sender.lower().strip()
            or physical["to_addr"].lower()!=recipient.lower().strip()
            or physical["status"]!="delivery_unknown"
            or physical["smtp_status"]!="delivery_unknown"
            or physical["attempt_count"]!=1
            or physical["error"]!="smtp_result_ambiguous"
            or physical["request_hash"]!=mail["approved_content_hash"]
            or physical["msgid"]!=mail["email_mcp_msgid"]
            or physical["smtp_message_id"]!=physical["msgid"]
            or physical["sent_at"] is not None):
        raise DeliveryEvidenceRefused("4193 one-use unknown receipt identity mismatch")
    delivered=_date(delivered_at_beijing)
    attempted=_date(physical["last_attempt_at"])
    finished=_date(physical["updated_at"])
    planned=_date(physical["send_at_cst"])
    diagnostic=_smtp_diagnostic(diagnostic_path,email_id,allow_legacy=allow_legacy)
    legacy=diagnostic.get("smtp_stage")=="legacy_stage_not_recorded"
    if legacy:
        observed=dt.datetime.fromisoformat(diagnostic["time_utc"])
        if observed.tzinfo is None or abs((observed.astimezone(dt.timezone(dt.timedelta(hours=8))).replace(tzinfo=None)-finished).total_seconds())>1 or delivered!=finished:
            raise DeliveryEvidenceRefused("Legacy exact exception timestamp mismatch")
    if not (0<=(delivered-attempted).total_seconds()<=_ALLOWED_WINDOW_SEC
            and abs((delivered-finished).total_seconds())<=_ALLOWED_WINDOW_SEC
            and 0<=(attempted-planned).total_seconds()<=(120 if legacy else _ALLOWED_WINDOW_SEC)
            and 0<=(delivered-planned).total_seconds()<=(120 if legacy else _ALLOWED_WINDOW_SEC)
            and (planned-_date(mail["send_at_beijing"])).total_seconds()==0):
        raise DeliveryEvidenceRefused("Provider delivery time does not correlate with one-use SMTP")
    for other in matches:
        if other["external_id"]==email_id or not other.get("last_attempt_at"):
            continue
        if (other["sender"].lower()==sender.lower().strip()
                and other["to_addr"].lower()==recipient.lower().strip()
                and abs((delivered-_date(other["last_attempt_at"])).total_seconds())
                <=_ALLOWED_WINDOW_SEC):
            raise DeliveryEvidenceRefused("Other SMTP attempt to recipient within correlation window")
    if conn.execute("SELECT 1 FROM events WHERE message_id=?",
                    (physical["msgid"],)).fetchone():
        raise DeliveryEvidenceRefused("A sent event already exists for this Message-ID")
    proof={
        "version":VERSION,"provider":provider,"provider_result":"delivered",
        "delivered_at_beijing":delivered_at_beijing,
        "screenshot_sha256":screenshot_sha256,
        "source":"owner-uploaded Hostinger outbound delivery-log screenshot",
        "correlation":"one unique approved CRM+4193 physical attempt / same sender, recipient and time",
        "exact_provider_message_id_visible":False,
        "owner_attested_same_message":True,
        "smtp_final_250_observed":False,
        "original_smtp_disconnect":diagnostic["exception_class"],
        "original_smtp_stage":diagnostic["smtp_stage"],
        "legacy_stage_evidence":legacy,
        "original_4193_terminal":"delivery_unknown",
        "original_4193_queue_unchanged":True,
        "automatically_retried":False,
        "sent_copy_in_imap_verified":False,
    }
    if dry_run:
        return {"ok":True,"id":email_id,"dry_run":True,
                "proposed_status":"sent",
                "provider_evidence_grade":"owner_attested_unique_correlation",
                "provider_delivered_at":delivered_at_beijing,
                "smtp_final_ack_observed":False,"no_resend":True}
    conn.execute("SAVEPOINT hostinger_delivery_reconcile")
    try:
        meta["provider_delivery_reconciliation"]=proof
        event=RESULTS._ensure_outbound_event(
            conn,mail,{"smtp_message_id":physical["msgid"],"status":"sent"},
            sent_at=delivered_at_beijing,
            source="Hostinger 投递日志 + 原4193独立记录人工核对",
            actor=ACTOR,
            outcome_override=(
                "Hostinger 出站日志已交付；4193 SMTP 确认缺失；"
                "基于唯一时间/收件人关联及负责人提供的服务商截图确认，不是SMTP成功回执"))
        stamp=now_str()
        changed=conn.execute("""UPDATE email_outbox SET
                status='sent',sent_at=?,smtp_message_id=?,
                delivery_status='provider_delivered_correlated',
                smtp_status='delivery_unknown',archive_status='unverified',
                needs_attention=0,error=NULL,crm_event_id=?,
                ai_metadata_json=?,updated_at=?
             WHERE id=? AND status='delivery_unconfirmed'
               AND sent_at IS NULL AND smtp_message_id IS NULL
               AND approved_content_hash=? AND email_mcp_msgid=?""",
             (delivered_at_beijing,physical["msgid"],event.get("event_id"),
              json.dumps(meta,ensure_ascii=False),stamp,email_id,
              mail["approved_content_hash"],physical["msgid"])).rowcount
        if changed!=1:
            raise DeliveryEvidenceRefused("Original CRM changed during reconciliation")
        SV.log_change(conn,"email_outbox",email_id,"status",
                      "delivery_unconfirmed","sent",actor=ACTOR,
                      reason=(f"负责人提供 Hostinger {delivered_at_beijing} 已交付日志；"
                              "4193 唯一原 SMTP 发件/收件人/审批内容及时间匹配；"
                              "CRM 业务送达已核实，SMTP 最终250始终未知，绝不重发"),
                      evidence=proof)
        SV.log_change(conn,"email_outbox",email_id,
                      "provider_delivery_reconciliation",None,
                      "provider_delivered_correlated",actor=ACTOR,
                      reason="服务商已交付（时间/收件人唯一关联；不伪造 SMTP 250 或 IMAP Sent）",
                      evidence=proof)
        conn.execute("RELEASE SAVEPOINT hostinger_delivery_reconcile")
        return {"ok":True,"changed":True,"id":email_id,"status":"sent",
                "provider_evidence_grade":"owner_attested_unique_correlation",
                "original_smtp_status":"delivery_unknown",
                "event_id":event.get("event_id"),"no_resend":True}
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT hostinger_delivery_reconcile")
        conn.execute("RELEASE SAVEPOINT hostinger_delivery_reconcile")
        raise
