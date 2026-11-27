"""Single-transaction CRM terminal reconciliation of signed 4193 unknown delivery.

This does not send/cancel SMTP and cannot turn unknown into failed, cancelled
or sent. A one-use physical claim is terminal in 4193, so a proven outcome
must leave the active CRM scheduled queue, while retaining evidence and
human review. Unrelated personal or historical transport is untouched.
"""
from __future__ import annotations

import sqlite3

import multi_sales_personal_result_gate as GATE
import multi_sales_step4_transport as TRANSPORT
import services as AUDIT
from db import now_str

ACTOR="4193_signed_terminal_result_reconciler"
UNKNOWN="delivery_unconfirmed"
ACTIVE=frozenset(("scheduled","sending"))
INTENT_STATES=frozenset(("accepted","delivery_unknown","cancel_requested"))
PRESEND_REASONS={
    'owner_revoked':'发送权限变化',
    'mime_invalid':'附件或邮件内容无法构建',
    'approval_changed':'审批或收件人资料发生变化',
    'recipient_hours':'客户当地工作时间或回复类型校验未通过',
    'release_revoked':'发送通道权限已撤销',
    'preflight_unknown':'发送前检查未通过',
    'smtp_connect':'SMTP 连接或登录失败（邮件未提交）',
}


class TerminalReconcileRefused(ValueError):
    pass


def apply_unknown(conn:sqlite3.Connection,email_id:str,receipt:dict,*,owner_user_id:str,
                  mailbox_account_id:str)->dict:
    if not email_id or not owner_user_id or not mailbox_account_id:
        raise TerminalReconcileRefused("Missing personal job identity")
    row=conn.execute("""SELECT * FROM email_outbox WHERE id=? AND
        sales_owner_user_id=? AND mailbox_account_id=?""",
        (email_id,owner_user_id,mailbox_account_id)).fetchone()
    if not row:raise TerminalReconcileRefused("Owner-bound mail not found")
    mail=dict(row)
    if mail["status"]==UNKNOWN:
        return {"changed":False,"status":UNKNOWN,"safe_to_auto_retry":False}
    if (mail["status"] not in ACTIVE or mail.get("sent_at")
            or mail.get("smtp_message_id") or mail.get("crm_event_id")
            or mail.get("approval_status")!="approved"):
        raise TerminalReconcileRefused("Only unconfirmed active approved mail may settle")
    if mail.get("transport_job_account_id")!=mailbox_account_id:
        raise TerminalReconcileRefused("Frozen personal transport account mismatch")
    try:
        job=GATE.verified_personal_result(mail,receipt)
    except GATE.PersonalResultError as exc:
        raise TerminalReconcileRefused("Signed result binding failed") from exc
    before_smtp=job.get("smtp_status")=="preflight_refused"
    accepted_no_archive=(job.get('smtp_status')=='accepted'
        and job.get('archive_status')=='unverified'
        and bool(job.get('sent_at')) and bool(job.get('smtp_message_id')))
    crash_unknown=job.get('smtp_status')=='unknown_after_worker_restart'
    reason=str(job.get("error") or "")
    if before_smtp and (
        not reason.startswith('presend:')
        or reason.partition(':')[2] not in PRESEND_REASONS):
        raise TerminalReconcileRefused("Unrecognized signed before-SMTP reason")
    if (job.get("status")!=UNKNOWN
            or job.get("smtp_status") not in (
                "delivery_unknown","preflight_refused",
                "unknown_after_worker_restart","accepted")
            or (bool(job.get("sent_at")) != bool(accepted_no_archive))
            or (job.get('smtp_status')=='accepted' and not accepted_no_archive)
            or not job.get("msgid")
            or job.get("msgid")!=mail.get("email_mcp_msgid")
            or not TRANSPORT.same_beijing_instant(
                job.get("send_at_beijing"),mail.get("send_at_beijing"))):
        raise TerminalReconcileRefused("No exact terminal physical receipt")
    intent=conn.execute("""SELECT * FROM personal_email_handoff_intents
        WHERE email_id=? AND sales_owner_user_id=? AND mailbox_account_id=?""",
        (email_id,owner_user_id,mailbox_account_id)).fetchone()
    if not intent or (
        intent["state"] not in INTENT_STATES
        or intent["approved_content_hash"]!=mail["approved_content_hash"]
        or intent["send_at_beijing"]!=mail["send_at_beijing"]
        or intent["remote_msgid"]!=job["msgid"]):
        raise TerminalReconcileRefused("Original personal handoff evidence mismatch")

    stamp=now_str()
    target_status='failed' if before_smtp else UNKNOWN
    smtp_state=str(job['smtp_status'])
    delivery_state=('blocked_before_smtp' if before_smtp
                    else 'smtp_accepted_archive_unverified' if accepted_no_archive
                    else UNKNOWN)
    err=("发送前检查未通过（"+PRESEND_REASONS[reason.partition(':')[2]]+
         "）；未调用 SMTP，原编号已停止且不会自动重发。"
         if before_smtp else
         "SMTP 已接受，Sent 归档尚未独立确认；不计入已发送，不再投递。"
         if accepted_no_archive else
         "发送执行中断，SMTP 结果未知；原编号已停止重发。"
         if crash_unknown else
         "4193 发送结果未确认；原编号已暂停重发，需进一步核实是否送达。")
    # Outer caller owns COMMIT. Savepoint ensures both outbox and handoff
    # change atomically when invoked from an existing result-sync connection.
    conn.execute("SAVEPOINT personal_4193_unknown")
    try:
        n=conn.execute("""UPDATE email_outbox SET status=?,
            smtp_status=?,delivery_status=?,
            needs_attention=1,error=?,updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND mailbox_account_id=?
              AND status IN ('scheduled','sending')
              AND approved_content_hash=? AND sent_at IS NULL
              AND smtp_message_id IS NULL AND crm_event_id IS NULL""",
            (target_status,smtp_state,delivery_state,err,stamp,
             email_id,owner_user_id,mailbox_account_id,
             mail["approved_content_hash"])).rowcount
        if n!=1:raise TerminalReconcileRefused("Concurrent mail state change")
        if intent["state"]!="delivery_unknown":
            n=conn.execute("""UPDATE personal_email_handoff_intents
               SET state='delivery_unknown',changed_at=?
               WHERE email_id=? AND state=? AND remote_msgid=?
                 AND mailbox_account_id=?""",
               (stamp,email_id,intent["state"],job["msgid"],mailbox_account_id)).rowcount
            if n!=1:raise TerminalReconcileRefused("Concurrent handoff state change")
            AUDIT.log_change(conn,"personal_email_handoff_intents",email_id,
                "state",intent["state"],"delivery_unknown",
                reason="4193 签名物理结果已封存，不能作为已取消或已发送",
                actor=ACTOR,
                evidence={"remote_signed":True,"smtp_attempt_completed":False,
                          "remote_state":UNKNOWN,"safe_to_auto_retry":False})
        AUDIT.log_change(conn,"email_outbox",email_id,"status",
            mail["status"],target_status,
            reason=err,actor=ACTOR,
            evidence={"remote_signed":True,
                      "remote_msgid":job["msgid"],
                      "remote_status":UNKNOWN,
                      "remote_smtp_status":smtp_state,
                      "preflight_refused_no_smtp":before_smtp,
                      "smtp_accepted_archive_unverified":accepted_no_archive,
                      "approved_hash":mail["approved_content_hash"],
                      "safe_to_auto_retry":False,
                      "smtp_sent_confirmed":False,"smtp_retry_requested":False})
        conn.execute("RELEASE SAVEPOINT personal_4193_unknown")
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT personal_4193_unknown")
        conn.execute("RELEASE SAVEPOINT personal_4193_unknown")
        raise
    return {"changed":True,"status":target_status,
            "requires_manual_reconciliation":not before_smtp,
            "safe_to_auto_retry":False,"smtp_sent_confirmed":False,
            "preflight_refused_no_smtp":before_smtp}
