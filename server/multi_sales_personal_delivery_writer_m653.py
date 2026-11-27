"""M6-53: sole 4180 Iris delivery/cancellation writer, signed GET evidence only.

No legacy worker, no live SMTP and no remote POST except one signed cancel
after a persisted cancel_requested claim. Every CRM change uses one tx.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from fastapi import HTTPException

import email_outbox_service as EOS
import email_result_service as RESULT
import multi_sales_formal_business as BUSINESS
import multi_sales_mailbox as MAIL
import multi_sales_personal_cancel_client_m647 as CANCEL
import multi_sales_personal_job_client_m646 as RECEIPT
import services as AUDIT
import multi_sales_cancelled_review_m700 as RESTORE
import multi_sales_step4_transport as UNIFIED
import multi_sales_personal_result_apply as PERSONAL_APPLY
import multi_sales_personal_sent_verifier as SENT_VERIFIER
from db import now_str

IRIS="iris@lanjingchemical.com"
SENT={"sent","sent_archive_failed"}
TERMINAL=SENT|{"failed"}

def _gate():
    if (os.environ.get("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"
        or os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")!="1"):
        raise HTTPException(409,"Iris 个人投递结果专属写入者未开放")

def _current(conn,actor,email_id):
    a=conn.execute("SELECT * FROM email_outbox WHERE id=? AND sales_owner_user_id=?",
                   (email_id,actor)).fetchone()
    b=conn.execute("""SELECT * FROM personal_email_handoff_intents
          WHERE email_id=? AND sales_owner_user_id=?""",(email_id,actor)).fetchone()
    if not a or not b:raise HTTPException(404,"非本人邮件或缺少持久交接意图")
    row,h=dict(a),dict(b)
    try:mail=MAIL.bound_mailbox(conn,actor,row["mailbox_account_id"],for_reconcile=True)
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(409,"历史 Iris 邮箱绑定已无法核对") from exc
    cancelled=(h["state"]=="cancelled" and row["status"]=="cancelled"
               and row["approval_status"]=="revoked"
               and row["approved_content_hash"] is None
               and row.get("transport_job_account_id") in
                   (None,row["mailbox_account_id"]))
    if ((not UNIFIED.selected(conn,actor,email_id)
         and mail["address_normalized"]!=IRIS)
        or mail.get("endpoint")!="http://127.0.0.1:4193"
        or h["sales_owner_user_id"]!=actor
        or h["mailbox_account_id"]!=row["mailbox_account_id"]
        or (not cancelled and h["approved_content_hash"]!=row["approved_content_hash"])
        or h["approved_content_hash"]!=row["content_hash"]
        or h["approved_content_hash"]!=EOS.compute_content_hash(row)
        or h["send_at_beijing"]!=row["send_at_beijing"]
        or not h["remote_msgid"] or row["email_mcp_msgid"]!=h["remote_msgid"]
        or (not cancelled and row.get("transport_job_account_id")!=row["mailbox_account_id"])):
        raise HTTPException(409,"原批准版本、独立发件邮箱和持久队列身份不一致")
    return row,h

def _receipt(db,actor,email_id,transport=None,key=None):
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",uri=True,timeout=8)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        if UNIFIED.selected(c,actor,email_id):
            return UNIFIED.receipt(c,actor,email_id,transport=transport,key=key)
        return RECEIPT.read(c,actor,email_id,transport=transport,key=key)

def _matches(job,h,email_id):
    return (job.get("ok") is True and job.get("external_id")==email_id
        and job.get("request_hash")==h["approved_content_hash"]
        and job.get("send_at_beijing")==h["send_at_beijing"]
        and job.get("msgid")==h["remote_msgid"]
        and job.get("mode")=="scheduled")

def _unknown(conn,row,h,reason):
    if h["state"]=="cancel_requested":
        return {"ok":False,"state":"cancel_requested","status":row["status"],
                "requires_reconciliation":True,"safe_to_auto_retry":False}
    if h["state"]=="accepted" and row["status"] in ("scheduled","sending"):
        when=now_str()
        conn.execute("""UPDATE personal_email_handoff_intents SET state='delivery_unknown',
            changed_at=? WHERE email_id=? AND state=?""",(when,row["id"],h["state"]))
        conn.execute("""UPDATE email_outbox SET delivery_status='delivery_unknown',
            needs_attention=1,updated_at=? WHERE id=? AND status IN ('scheduled','sending')""",
            (when,row["id"]))
        if h["state"]!="delivery_unknown":
            AUDIT.log_change(conn,"personal_email_handoff_intents",row["id"],
                             "state",h["state"],"delivery_unknown",
                             reason=reason,actor="personal_delivery_reconciler")
    return {"ok":False,"state":"delivery_unknown","status":row["status"],
            "requires_reconciliation":True,"safe_to_auto_retry":False}

def _apply(db,actor,email_id,evidence):
    def work(conn):
        row,h=_current(conn,actor,email_id)
        if h["state"]=="cancelled":
            followup=RESTORE.existing(conn,row,actor)
            return {**(followup or {}),"ok":True,"state":"cancelled",
                "status":row["status"],
                "replacement_status":(followup or {}).get('status'),
                "changed":False,"safe_to_auto_retry":False}
        if h["state"] not in ("accepted","delivery_unknown","cancel_requested"):
            raise HTTPException(409,"尚未确认跨库排程，不允许回写投递状态")
        job=(evidence.get("job") or {}) if evidence and evidence.get("found") else {}
        if not _matches(job,h,email_id):
            return _unknown(conn,row,h,"4193 签名回执缺失或不可变标识不一致")
        status=job.get("status")
        if row["status"] in TERMINAL:
            return {"ok":row["status"]==status,"state":h["state"],
                    "status":row["status"],"changed":False,
                    "terminal_conflict":row["status"]!=status,
                    "safe_to_auto_retry":False}
        if status in TERMINAL:
            if row["status"] not in ("scheduled","sending"):
                return {"ok":False,"state":h["state"],"status":row["status"],
                        "terminal_conflict":True,"safe_to_auto_retry":False}
            if (status in SENT and (not job.get("smtp_message_id") or not job.get("sent_at")
                                    or job.get("smtp_status") in ("failed","cancelled"))):
                return _unknown(conn,row,h,"4193 缺少真实 SMTP 接受证据")
            if status=="failed" and (job.get("smtp_message_id") or job.get("sent_at")):
                return _unknown(conn,row,h,"4193 失败结果与 SMTP 接受证据相互冲突")
            if UNIFIED.selected(conn,actor,email_id):
                if status not in SENT:
                    return _unknown(conn,row,h,'4193 失败未能独立证明未投递')
                try:
                    applied=PERSONAL_APPLY.apply(conn,email_id,evidence,
                        owner_user_id=actor,
                        mailbox_account_id=row['mailbox_account_id'],
                        sent_verifier=SENT_VERIFIER.verify)
                except PERSONAL_APPLY.PersonalApplyError:
                    return _unknown(conn,row,h,'4193 CRM 回写门禁未开放或证明不完整')
                if not applied.get('changed'):
                    return _unknown(conn,row,h,'Sent 尚未获得本账号独立认证')
            else:
                applied=RESULT.apply_email_result(conn,email_id,job)
            if applied.get("conflict"):raise HTTPException(409,"已终结邮件状态冲突")
            if h["state"]!="accepted":
                conn.execute("""UPDATE personal_email_handoff_intents
                    SET state='accepted',changed_at=? WHERE email_id=? AND state=?""",
                    (now_str(),email_id,h["state"]))
                AUDIT.log_change(conn,"personal_email_handoff_intents",email_id,
                                 "state",h["state"],"accepted",
                                 reason="4193 正式终态已回写原 CRM",actor="personal_delivery_reconciler")
            return {"ok":True,"state":"accepted","status":status,
                    "changed":bool(applied.get("changed")),
                    "event_id":applied.get("event_id"),"safe_to_auto_retry":False}
        if status=="cancelled":
            if (h["state"]!="cancel_requested" or row["status"]!="scheduled"
                or row["approval_status"]!="approved"
                or job.get("sent_at") or job.get("smtp_message_id")
                or job.get("last_attempt_at") or job.get("smtp_status")
                or int(job.get("retry_count") or 0)!=0
                or (UNIFIED.selected(conn,actor,email_id)
                    and int(job.get('attempt_count') or 0)!=0)):
                return _unknown(conn,row,h,"取消没有本地意图或已经发出")
            when=now_str()
            n=conn.execute("""UPDATE email_outbox SET status='cancelled',
                approval_status='revoked',approved_at=NULL,approved_by_user_id=NULL,
                approved_by=NULL,approved_content_hash=NULL,
                needs_attention=0,error=NULL,updated_at=?
                WHERE id=? AND sales_owner_user_id=? AND status='scheduled'
                  AND approved_content_hash=? AND email_mcp_msgid=?""",
                (when,email_id,actor,h["approved_content_hash"],h["remote_msgid"])).rowcount
            if n!=1:raise HTTPException(409,"取消回执和本地已审批版本发生冲突")
            sealed=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                     (email_id,)).fetchone())
            copy=RESTORE.create(conn,sealed,actor)
            n=conn.execute("""UPDATE personal_email_handoff_intents
                 SET state='cancelled',changed_at=?
                 WHERE email_id=? AND state='cancel_requested' AND remote_msgid=?""",
                 (when,email_id,h["remote_msgid"])).rowcount
            if n!=1:raise HTTPException(409,"取消意图发生并发变化")
            AUDIT.log_change(conn,"email_outbox",email_id,"status",row["status"],
                             "cancelled",
                             reason=("4193 确认取消且无 SMTP 尝试，旧编号永久封存"
                                     +("; 新待审核稿 "+str(copy["new_id"])
                                        if copy.get("new_id") else "; 不创建旧收件人副本："+str(copy.get("skip_reason") or "未恢复"))),
                             actor="personal_delivery_reconciler")
            if copy.get("new_id") and not copy.get("already_exists"):
                AUDIT.log_change(conn,"email_outbox",copy["new_id"],"created",
                                 None,"awaiting_approval",
                                 reason="本人原邮件原封内容独立新编号待审，不继承旧批准",
                                 actor="personal_delivery_reconciler")
            AUDIT.log_change(conn,"personal_email_handoff_intents",email_id,
                             "state","cancel_requested","cancelled",
                             reason="4193 独立签名回执",actor="personal_delivery_reconciler")
            return {**copy,"ok":True,"state":"cancelled","status":"cancelled",
                    "replacement_status":copy.get('status'),
                    "approval_revoked":True,"changed":True,
                    "safe_to_auto_retry":False}
        if status in ("pending","scheduled"):
            if h["state"]=="delivery_unknown":
                conn.execute("""UPDATE personal_email_handoff_intents SET
                    state='accepted',changed_at=? WHERE email_id=? AND state=?""",
                    (now_str(),email_id,h["state"]))
                conn.execute("""UPDATE email_outbox SET needs_attention=0,
                    delivery_status=NULL,updated_at=? WHERE id=? AND status IN ('scheduled','sending')""",
                    (now_str(),email_id))
            return {"ok":True,"state":h["state"] if h["state"]!="delivery_unknown" else "accepted",
                    "status":row["status"],"changed":False,
                    "cancel_not_confirmed":h["state"]=="cancel_requested",
                    "safe_to_auto_retry":False}
        if status=="sending":
            if h["state"]=="cancel_requested":
                return {"ok":False,"state":"cancel_requested",
                        "status":row["status"],"safe_to_auto_retry":False}
            n=conn.execute("""UPDATE email_outbox SET status='sending',updated_at=?
                WHERE id=? AND status='scheduled'""",(now_str(),email_id)).rowcount
            return {"ok":True,"state":h["state"],"status":"sending",
                    "changed":bool(n),"safe_to_auto_retry":False}
        return _unknown(conn,row,h,"4193 邮件状态未知")
    return BUSINESS._tx(db,work)

def reconcile(db,actor,email_id,*,transport=None,receipt_key=None):
    _gate()
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",uri=True,timeout=8)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        _current(c,actor,email_id)
    try:found=_receipt(db,actor,email_id,transport,receipt_key)
    except (RECEIPT.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):found=None
    return _apply(db,actor,email_id,found)

def cancel_once(db,actor,email_id,*,transport=None,receipt_key=None,cancel_key=None):
    """Only one signed cancel POST ever; a retry is a pure receipt read."""
    _gate()
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",uri=True,timeout=8)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        row,h=_current(c,actor,email_id)
        if h["state"]!="accepted":
            return reconcile(db,actor,email_id,transport=transport,receipt_key=receipt_key)
        if row["status"]!="scheduled":
            raise HTTPException(409,"只能取消已排程且尚未发送的邮件")
        u=c.execute("SELECT status FROM crm_users WHERE id=?",(actor,)).fetchone()
        if not u or u[0]!="active":
            raise HTTPException(403,"停用员工只能对账，不能新建取消请求")
    try:pre=_receipt(db,actor,email_id,transport,receipt_key)
    except (RECEIPT.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):
        return {"ok":False,"state":"accepted","requires_reconciliation":True,
                "safe_to_auto_retry":False}
    job=(pre.get("job") or {}) if pre.get("found") else {}
    if not _matches(job,h,email_id) or job.get("status") not in ("pending","scheduled"):
        return reconcile(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    def claim(conn):
        out,intent=_current(conn,actor,email_id)
        if out["status"]!="scheduled" or intent["state"]!="accepted":return False
        n=conn.execute("""UPDATE personal_email_handoff_intents
            SET state='cancel_requested',changed_at=?
            WHERE email_id=? AND state='accepted' AND remote_msgid=?""",
            (now_str(),email_id,job["msgid"])).rowcount
        if n!=1:raise HTTPException(409,"取消意图已由其他进程处理")
        AUDIT.log_change(conn,"personal_email_handoff_intents",email_id,
            "state","accepted","cancel_requested",
            reason="远端取消前已提交持久单次意图",actor="personal_delivery_reconciler")
        return True
    if not BUSINESS._tx(db,claim):
        return reconcile(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    try:
        with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",uri=True,timeout=8)) as c:
            c.row_factory=sqlite3.Row
            c.execute("PRAGMA query_only=ON")
            if UNIFIED.selected(c,actor,email_id):
                UNIFIED.cancel(c,actor,email_id,
                               transport=transport,key=cancel_key)
            else:
                CANCEL.request(c,actor,email_id,transport=transport,key=cancel_key)
    except (CANCEL.PrivateCancelError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):pass
    return reconcile(db,actor,email_id,transport=transport,receipt_key=receipt_key)
