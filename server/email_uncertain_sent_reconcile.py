"""Safe, bounded Sent-folder reconciliation of archived ambiguous SMTP attempts.

An original delivery_unconfirmed record remains immutable as to delivery.
A distinct subsequently verified Sent email can close its *business followup*
without claiming the earlier SMTP operation succeeded. No sends/retries here.
"""
from __future__ import annotations
import datetime as dt
import json

import email_mcp_client as EMC
import multi_sales_email_dispatch as PERSONAL_EMAIL
import services as SV
from db import get_conn, now_str

VERSION = "uncertain-sent-history-reconcile-v1"
CHECK_INTERVAL_HOURS = 24


def _valid_sent_match(data, mid):
    if not data or data.get("ok") is not True:
        raise ValueError("Email MCP Sent query was not successful")
    if data.get("status") != "history_search" or str(data.get("folder") or "").lower() != "sent":
        raise ValueError("Email MCP returned a non-Sent search")
    return any(str(item.get("message_id") or "").strip() == str(mid).strip()
               for item in (data.get("items") or []))


def _read_meta(raw):
    try:
        value=json.loads(raw or "{}")
        return value if isinstance(value,dict) else {}
    except (ValueError,TypeError):
        return {}


def _due(meta, stamp):
    prior=meta.get("delivery_sent_reconciliation") or {}
    # A verified, independently sent successor closes the operational case.
    # The old uncertain original stays archived; no daily repeat checks.
    if prior.get("conclusion")=="replacement_sent_confirmed":
        return False
    last=str(prior.get("checked_at") or "")
    try:
        return (dt.datetime.fromisoformat(stamp)
                -dt.datetime.fromisoformat(last)).total_seconds() >= CHECK_INTERVAL_HOURS*3600
    except ValueError:
        return True


def reconcile_one(conn, original, *, actor="sent_history_reconciler"):
    """Read-only Email MCP calls + audited metadata/attention update only."""
    original=dict(original)
    mid=original.get("smtp_message_id")
    if original.get("status")!="delivery_unconfirmed" or not mid:
        return {"id":original["id"],"skipped":"not_uncertain_or_missing_message_id"}
    meta=_read_meta(original.get("ai_metadata_json"))
    stamp=now_str()
    if not _due(meta,stamp):
        return {"id":original["id"],"skipped":"recently_checked"}
    # Verify right mailbox via email_mcp_client health-identity preflight.
    job=PERSONAL_EMAIL.job(conn,original,original["id"])
    if (job.get("external_id") != original["id"] or
            str(job.get("smtp_message_id") or "") != mid):
        raise ValueError("Durable SMTP job identity mismatch; no CRM update")
    original_search=PERSONAL_EMAIL.history_search(conn,original,
        folder="Sent",criterion=f'HEADER Message-ID "{mid}"',limit=30)
    original_in_sent=_valid_sent_match(original_search,mid)

    replacement_id=str(meta.get("replacement_review_draft_id") or "")
    replacement=None
    replacement_found=False
    if replacement_id:
        x=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                       (replacement_id,)).fetchone()
        if x:
            replacement=dict(x)
            if (replacement["customer_id"]==original["customer_id"]
                    and str(replacement["to_addr"] or "").casefold()==
                         str(original["to_addr"] or "").casefold()
                    and replacement["status"] in ("sent","sent_archive_failed")
                    and replacement.get("sent_at") and replacement.get("smtp_message_id")):
                j=PERSONAL_EMAIL.job(conn,replacement,replacement_id)
                if (j.get("external_id")==replacement_id and j.get("status") in
                        ("sent","sent_archive_failed") and
                        str(j.get("smtp_message_id") or "")==
                        str(replacement["smtp_message_id"])):
                    found=PERSONAL_EMAIL.history_search(conn,replacement,
                        folder="Sent",
                        criterion=f'HEADER Message-ID "{replacement["smtp_message_id"]}"',
                        limit=30)
                    replacement_found=_valid_sent_match(
                        found,replacement["smtp_message_id"])

    if replacement_found:
        conclusion="replacement_sent_confirmed"
        attention=0
    elif original_in_sent:
        conclusion="original_found_in_sent"
        attention=0
    else:
        conclusion="no_successful_sent_evidence"
        attention=1
    evidence={
        "version":VERSION,"checked_at":stamp,"mailbox":"lanjing",
        "original_message_id_in_sent":bool(original_in_sent),
        "replacement_id":replacement_id if replacement_found else None,
        "replacement_message_id_in_sent":bool(replacement_found),
        "conclusion":conclusion,
        "original_smtp_acceptance_still_unconfirmed":not original_in_sent,
        "no_sent_match_is_not_proof_of_non_delivery":True,
        "no_retry":True,
    }
    prev=meta.get("delivery_sent_reconciliation")
    meta["delivery_sent_reconciliation"]=evidence
    before=int(original.get("needs_attention") or 0)
    if conn.execute("""UPDATE email_outbox SET ai_metadata_json=?,
        needs_attention=?,updated_at=?
        WHERE id=? AND status='delivery_unconfirmed'
          AND smtp_message_id=?""",
        (json.dumps(meta,ensure_ascii=False),attention,stamp,
         original["id"],mid)).rowcount!=1:
        raise ValueError("Original mail changed before reconciliation")
    if not prev or prev.get("conclusion") != conclusion:
        SV.log_change(conn,"email_outbox",original["id"],
             "delivery_sent_reconciliation",prev.get("conclusion") if prev else None,
             conclusion,actor=actor,
             reason=("Sent 中已核实独立的新编号后续邮件，原邮件 SMTP 结果仍不可推断"
                     if replacement_found else
                     "Sent 未检索到原邮件成功记录；原 SMTP 不确定，继续禁止重发"
                     if not original_in_sent else
                     "原邮件 Message-ID 已出现在 Sent；仍保留传输结果历史"))
    SV.log_change(conn,"email_outbox",original["id"],
                  "needs_attention",before,attention,
                  actor=actor,reason="Sent 独立核验决定业务人工跟进提醒；不改变原邮件发送结论")
    return {"id":original["id"],"conclusion":conclusion,
            "replacement_id":replacement_id if replacement_found else None,
            "needs_attention":attention,"sent":False,
            "original_delivery_status_unchanged":True}


def run_batch(*, limit=3):
    """Called by the existing autonomous Orchestrator; never schedules/sends."""
    conn=get_conn()
    outputs=[]
    try:
        rows=conn.execute(
            """SELECT * FROM email_outbox
               WHERE status='delivery_unconfirmed'
               ORDER BY updated_at,id LIMIT ?""",
            (max(1,min(int(limit),10)),)).fetchall()
        for row in rows:
            try:
                outcome=reconcile_one(conn,dict(row))
                conn.commit()
                outputs.append(outcome)
            except Exception as exc:
                conn.rollback()
                outputs.append({"id":row["id"],"error":str(exc)[:170],
                                "updated":False,"sent":False})
        return {"ok":True,"version":VERSION,"items":outputs,
                "reconciled":sum("conclusion" in o for o in outputs),
                "sent":False,"retry":False}
    finally:
        conn.close()
