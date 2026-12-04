"""Owner-confirmed Iris immediate mail, durable claim then signed GET/POST/GET.

No automatic approval, retry POST or cross-user SMTP. Only genuine replies to
inbound mail without a frozen future schedule may use this route. The same
original CRM pre-send policy and SMTP MIME proof apply as for Alex.
"""
from __future__ import annotations

import os
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
from fastapi import HTTPException

import email_outbox_service as EOS
import email_local_hours_policy as HOURS
import email_result_service as RESULT
import email_reply_builder as THREAD
import multi_sales_formal_business as BUSINESS
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_personal_job_client_m646 as READER
import multi_sales_personal_immediate_wire_m700 as WIRE
import multi_sales_step4_transport as UNIFIED
import multi_sales_personal_result_apply as PERSONAL_APPLY
import multi_sales_personal_sent_verifier as SENT_VERIFIER
from db import now_str

SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_immediate_intents(
 email_id TEXT PRIMARY KEY,
 sales_owner_user_id TEXT NOT NULL,
 mailbox_account_id TEXT NOT NULL,
 approved_content_hash TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('in_flight','needs_reconcile','settled')),
 remote_msgid TEXT,
 created_at TEXT NOT NULL,
 changed_at TEXT NOT NULL
)"""
IRIS="iris@lanjingchemical.com"
ENDPOINT="http://127.0.0.1:4193"


def _gate():
    if (os.environ.get("CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_PERSONAL_APPROVAL_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")!="1"
        or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"):
        raise HTTPException(409,"个人即时发送尚未正式开放")


def _receipt_gate():
    if (os.environ.get("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")!="1"
        or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"):
        raise HTTPException(409,"个人邮件回执对账尚未开放")


def _owned(conn,actor,email_id):
    row,mail=DRAFT._mine(conn,actor,email_id)
    if ((not UNIFIED.selected(conn,actor,email_id)
         and mail["address_normalized"]!=IRIS) or mail.get("endpoint")!=ENDPOINT):
        raise HTTPException(409,"即时发送必须使用本人独立的 Iris 发件服务")
    return row


def _preflight(conn,actor,email_id,expected_hash,*,attempt=False):
    row=_owned(conn,actor,email_id)
    if (not isinstance(expected_hash,str) or len(expected_hash)!=64
        or row.get("status")!="approved"
        or row.get("approval_status")!="approved"
        or not row.get("approved_at") or row.get("approved_by_user_id")!=actor
        or row.get("review_held_at") or row.get("sent_at")
        or row.get("smtp_message_id") or row.get("email_mcp_msgid")
        or row.get("crm_event_id") or row.get("send_at_beijing")
        or not row.get("reply_to_inbound_id")
        or EOS.compute_content_hash(row)!=expected_hash
        or row.get("content_hash")!=expected_hash
        or row.get("approved_content_hash")!=expected_hash
        or not EOS.approval_valid(row)
        or conn.execute("""SELECT 1 FROM personal_email_handoff_intents
                           WHERE email_id=?""",(email_id,)).fetchone()):
        raise HTTPException(409,"本人即时发送仅限未排程、真实客户来信的有效审批版本")
    parent=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                        (row["reply_to_inbound_id"],)).fetchone()
    if not parent:
        raise HTTPException(409,"原始客户来信不存在")
    inbound=dict(parent)
    mid,refs=THREAD.reply_thread_fields(inbound)
    try: frozen_refs=json.loads(row.get("references_json") or "[]")
    except (TypeError,ValueError): frozen_refs=[]
    import email_reply_all_recipients as REPLY_ALL
    if (inbound.get("mailbox_account_id")!=row["mailbox_account_id"]
        or inbound.get("customer_id")!=row["customer_id"]
        or not REPLY_ALL.reply_to_addresses_match_parent(
            inbound, row.get("to_addr"))
        or mid!=row.get("in_reply_to") or refs!=frozen_refs
        or not THREAD.has_matching_parent_quote(row.get("body_text"),
                                                row.get("body_html"),inbound)):
        raise HTTPException(409,"即时回复必须保留原始客户来信的完整引用和线程")
    errors=HOURS.plan_errors(conn,row,"send_now")
    errors+=EOS.pre_send_errors(conn,row,"send_now")
    if errors:
        # Personal 4193 immediate replies must use the SAME explanatory
        # contract as the original 4180 dispatch preflight. The underlying
        # proof/approval guards above remain independently authoritative.
        import lanjing_mail_gate_audit as MAIL_AUDIT
        raise HTTPException(409,MAIL_AUDIT.explain_refusal(
            list(dict.fromkeys(errors)),row=row,stage="personal_immediate",
            persist=attempt,max_chars=1200,conn=conn))
    payload=EOS.mcp_payload(row,include_schedule_time=False,conn=conn)
    sender=DRAFT._mine(conn,actor,email_id)[1]['address_normalized']
    payload["expected_sender"]=sender
    PROOF.verify(conn,payload,mode="send",worker_sender=sender,worker_endpoint=ENDPOINT)
    if UNIFIED.selected(conn,actor,email_id):
        payload['send_at_beijing']=''
    return row,payload


def inspect(conn,actor,email_id):
    """Read-only, not an SMTP/send grant. Suitable for a preflight UI."""
    row=_owned(conn,actor,email_id)
    if not row.get("reply_to_inbound_id"):
        return {"eligible":False,"reason":"开发邮件必须按客户当地工作时间定时"}
    if row.get("send_at_beijing"):
        return {"eligible":False,"reason":"此版本已绑定定时计划，须修改并重新审批"}
    if row.get("status")!="approved" or not EOS.approval_valid(row):
        return {"eligible":False,"reason":"须先由本人批准当前版本"}
    try:
        _preflight(conn,actor,email_id,row["content_hash"])
    except (HTTPException,ValueError,sqlite3.Error) as exc:
        return {"eligible":False,"reason":str(getattr(exc,"detail",str(exc)))}
    return {"eligible":True,"reason":""}


def _read(db,actor,email_id,*,transport=None,receipt_key=None):
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro",
                                 uri=True,timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        if UNIFIED.selected(conn,actor,email_id):
            return UNIFIED.receipt(conn,actor,email_id,
                                   transport=transport,key=receipt_key)
        return READER.read(conn,actor,email_id,transport=transport,key=receipt_key)


def _mark_unknown(db,actor,email_id):
    def work(conn):
        h=conn.execute("""SELECT * FROM personal_email_immediate_intents
             WHERE email_id=? AND sales_owner_user_id=?""",(email_id,actor)).fetchone()
        if not h:
            raise HTTPException(404,"本人即时发送记录不存在")
        if h["state"]=="in_flight":
            conn.execute("""UPDATE personal_email_immediate_intents
                SET state='needs_reconcile',changed_at=?
                WHERE email_id=? AND state='in_flight'""",(now_str(),email_id))
        return {"ok":False,"state":"needs_reconcile",
                "requires_reconciliation":True,"safe_to_auto_retry":False}
    return BUSINESS._tx(db,work)


def _settle(db,actor,email_id,remote):
    def work(conn):
        row=_owned(conn,actor,email_id)
        h=conn.execute("""SELECT * FROM personal_email_immediate_intents
            WHERE email_id=? AND sales_owner_user_id=?""",(email_id,actor)).fetchone()
        if not h:
            raise HTTPException(404,"没有持久即时发送意图")
        if (h["mailbox_account_id"]!=row["mailbox_account_id"]
            or h["approved_content_hash"]!=row["content_hash"]
            or h["approved_content_hash"]!=row["approved_content_hash"]):
            raise HTTPException(409,"原批准内容与即时发送记录不一致")
        job=(remote.get("job") or {}) if remote.get("found") else {}
        status=job.get("status")
        exact=(job.get("ok") is True and job.get("external_id")==email_id
               and job.get("request_hash")==h["approved_content_hash"]
               and job.get("mode")=="immediate"
               and not job.get("send_at_beijing")
               and isinstance(job.get("msgid"),str) and bool(job["msgid"])
               and (not h["remote_msgid"] or job["msgid"]==h["remote_msgid"]))
        if not exact or status not in ("sent","sent_archive_failed","scheduled",
                                       "pending","sending","failed"):
            if h["state"]!="settled":
                conn.execute("""UPDATE personal_email_immediate_intents
                    SET state='needs_reconcile',changed_at=?
                    WHERE email_id=? AND state IN ('in_flight','needs_reconcile')""",
                    (now_str(),email_id))
            return {"ok":False,"state":"needs_reconcile","safe_to_auto_retry":False,
                    "requires_reconciliation":True}
        if status=="failed" or (status in ("sent","sent_archive_failed")
                               and (not job.get("sent_at") or not job.get("smtp_message_id"))):
            return {"ok":False,"state":"needs_reconcile","safe_to_auto_retry":False,
                    "requires_reconciliation":True}
        if status=="sending":
            return {"ok":False,"state":"needs_reconcile","safe_to_auto_retry":False,
                    "requires_reconciliation":True}
        # A pre-SMTP reconnect failure may be queued, but must not be marked sent.
        # Return actual status and await later signed GET, never repeat POST.
        if UNIFIED.selected(conn,actor,email_id):
            if status not in ('sent','sent_archive_failed'):
                return {'ok':False,'state':'needs_reconcile','status':status,
                        'safe_to_auto_retry':False,
                        'requires_reconciliation':True}
            try:
                result=PERSONAL_APPLY.apply(conn,email_id,remote,
                    owner_user_id=actor,mailbox_account_id=row['mailbox_account_id'],
                    sent_verifier=SENT_VERIFIER.verify)
            except PERSONAL_APPLY.PersonalApplyError:
                return {'ok':False,'state':'needs_reconcile','status':status,
                        'safe_to_auto_retry':False,
                        'requires_reconciliation':True}
            if not result.get('changed'):
                return {'ok':False,'state':'needs_reconcile','status':status,
                        'safe_to_auto_retry':False,
                        'requires_reconciliation':True}
        else:
            result=RESULT.apply_email_result(conn,email_id,job)
        if result.get("conflict"):
            raise HTTPException(409,"正式 CRM 结果与独立队列回执冲突")
        conn.execute("""UPDATE email_outbox SET transport_job_account_id=?
            WHERE id=? AND sales_owner_user_id=?""",
            (row["mailbox_account_id"],email_id,actor))
        conn.execute("""UPDATE personal_email_immediate_intents SET
            state='settled',remote_msgid=?,changed_at=?
            WHERE email_id=? AND sales_owner_user_id=?""",
            (job["msgid"],now_str(),email_id,actor))
        return {"ok":True,"state":"settled","status":result.get("status"),
                "email_sent":result.get("status") in ("sent","sent_archive_failed"),
                "safe_to_auto_retry":False}
    return BUSINESS._tx(db,work)


def reconcile(db,actor,email_id,*,transport=None,receipt_key=None):
    _receipt_gate()
    try: remote=_read(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):
        return _mark_unknown(db,actor,email_id)
    return _settle(db,actor,email_id,remote)


def send_once(db,actor,email_id,expected_hash,*,transport=None,
              receipt_key=None,immediate_key=None):
    """One durable claim; all later visits are signed GET only."""
    _gate()
    def claim(conn):
        import database_access as DB_ACCESS
        if not DB_ACCESS.table_exists(conn,"personal_email_immediate_intents"):
            conn.execute(SCHEMA)
        old=conn.execute("""SELECT * FROM personal_email_immediate_intents
             WHERE email_id=?""",(email_id,)).fetchone()
        if old:
            if old["sales_owner_user_id"]!=actor or old["approved_content_hash"]!=expected_hash:
                raise HTTPException(409,"已存在另一版本即时发送记录")
            return False
        row,payload=_preflight(conn,actor,email_id,expected_hash,attempt=True)
        stamp=now_str()
        conn.execute("""INSERT INTO personal_email_immediate_intents(
            email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
            state,created_at,changed_at) VALUES(?,?,?,?,'in_flight',?,?)""",
            (email_id,actor,row["mailbox_account_id"],expected_hash,stamp,stamp))
        return payload
    payload=BUSINESS._tx(db,claim)
    if payload is False:
        return reconcile(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    try: remote=_read(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):
        return _mark_unknown(db,actor,email_id)
    if remote.get("found"):return _settle(db,actor,email_id,remote)
    if remote.get("status")!="not_found":
        return _mark_unknown(db,actor,email_id)
    # Single-use unified 4193 immediate route, never old Iris POST endpoint.
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+'?mode=ro',
                                uri=True,timeout=7)) as owner_source:
        owner_source.row_factory=sqlite3.Row
        owner_source.execute('PRAGMA query_only=ON')
        if UNIFIED.selected(owner_source,actor,email_id):
            try:
                UNIFIED.immediate(owner_source,actor,email_id,payload,
                                  transport=transport,key=immediate_key)
            except (UNIFIED.Step4TransportDenied,httpx.HTTPError,sqlite3.Error):
                pass  # Unknown network outcome requires GET, never retry POST.
            try:verified=_read(db,actor,email_id,
                               transport=transport,receipt_key=receipt_key)
            except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
                    sqlite3.Error,OSError):
                return _mark_unknown(db,actor,email_id)
            return _settle(db,actor,email_id,verified)
    # Only a single POST can occur for the persisted in_flight claim.
    try:
        with httpx.Client(timeout=48,transport=transport,trust_env=False) as http:
            h=http.get(ENDPOINT+"/health")
            health=h.json()
            if (h.status_code!=200 or health.get("ok") is not True
                or health.get("mailbox_id")!=IRIS
                or health.get("account_isolated") is not True
                or health.get("outbound_enabled") is not True
                or health.get("read_only") is not False):
                raise ValueError("个人发送服务身份或安全状态不匹配")
            body=WIRE.canonical(WIRE.envelope(email_id,expected_hash,payload))
            head=WIRE.signed_headers(email_id,actor,body,key=immediate_key)
            # ACK is not proof of SMTP delivery and never permits retry.
            http.post(ENDPOINT+WIRE.target(email_id),content=body,
                      headers={**head,"Content-Type":"application/json"})
    except (httpx.HTTPError,ValueError,WIRE.ImmediateAuthError):
        pass
    try: verified=_read(db,actor,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            sqlite3.Error,OSError):
        return _mark_unknown(db,actor,email_id)
    return _settle(db,actor,email_id,verified)
