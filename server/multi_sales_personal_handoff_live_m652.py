"""M6-52 single 4180 state-writer for two independently committed mail queues.

Every network failure is ambiguous. Once a local attempt is recorded
in_flight, NEVER POST again; only reconcile the HMAC-signed GET result.
The business release remains OFF in launchd and this code adds no worker.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from datetime import datetime,timedelta
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo
from fastapi import HTTPException

import email_outbox_service as EOS
import email_local_hours_policy as HOURS
import multi_sales_attachment_receipt_m643 as FILES
import multi_sales_formal_business as DB
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_mailbox as MAIL
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_enqueue_m652 as CONTRACT
import multi_sales_personal_enqueue_client_m652 as CLIENT
import multi_sales_personal_job_client_m646 as READER
import multi_sales_step4_transport as UNIFIED
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import services as AUDIT
from db import now_str

def _gate():
    if (os.environ.get("CRM_PERSONAL_APPROVAL_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_PERSONAL_HANDOFF_PREPARE_ENABLED")!="1"
        or os.environ.get("CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED")!="1"
        or os.environ.get("CRM_ACTIVE_COMPANY")!="LANJING"
        or os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")!="1"):
        raise HTTPException(409,"4193 员工本人邮箱定时交接尚未开放；请检查统一服务就绪及权限开关")

def _current(conn,uid,email_id):
    row,mail=DRAFT._mine(conn,uid,email_id)
    if (not UNIFIED.selected(conn,uid,email_id)
        and mail["address_normalized"]!=CONTRACT.IRIS
        or mail.get("endpoint")!="http://127.0.0.1:4193"
        or row.get("status") not in ("approved","scheduled")
        or row.get("approval_status")!="approved"
        or row.get("approved_by_user_id")!=uid
        or row.get("review_held_at") or not row.get("approved_at")
        or not EOS.approval_valid(row)
        or row.get("approved_content_hash")!=EOS.compute_content_hash(row)):
        raise HTTPException(409,"本人原版 CRM 审批或邮箱身份已失效")
    intent=conn.execute("SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
                        (email_id,)).fetchone()
    if not intent:raise HTTPException(409,"没有持久交接意图，不可排程")
    h=dict(intent)
    if (h["sales_owner_user_id"]!=uid or
        h["mailbox_account_id"]!=row["mailbox_account_id"] or
        h["approved_content_hash"]!=row["approved_content_hash"] or
        h["send_at_beijing"]!=row["send_at_beijing"]):
        raise HTTPException(409,"不可变交接意图与原批准版本不一致")
    if FILES._attachments(row):FILES.verify_at_dispatch(conn,row)
    return row,h

def _read(database:Path,uid,email_id,*,transport=None,receipt_key=None):
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        if UNIFIED.selected(conn,uid,email_id):
            return UNIFIED.receipt(conn,uid,email_id,transport=transport,
                                   key=receipt_key)
        return READER.read(conn,uid,email_id,transport=transport,key=receipt_key)

def _mark_unknown(database,uid,email_id):
    def work(conn):
        _,h=_current(conn,uid,email_id)
        if h["state"]=="accepted":
            return {"ok":False,"state":"accepted","new_dispatch":False,
                    "safe_to_auto_retry":False,"requires_delivery_reconciliation":True}
        if h["state"] in ("in_flight","prepared"):
            conn.execute("""UPDATE personal_email_handoff_intents
                SET state='needs_reconcile',changed_at=? WHERE email_id=?
                    AND state=?""",(now_str(),email_id,h["state"]))
        return {"ok":False,"state":"needs_reconcile","new_dispatch":False,
                "safe_to_auto_retry":False,"requires_reconciliation":True}
    return DB._tx(database,work)


def _unattempted_receipt_failure(database,uid,email_id):
    """Unclaim a first signed-GET failure before any outbound POST.

    Once a POST is attempted, all uncertain results still enter
    needs_reconcile. This helper never re-arms older needs_reconcile intents.
    """
    def work(conn):
        row,h=_current(conn,uid,email_id)
        if h['state']!='in_flight' or row['status']!='approved' or h['remote_msgid']:
            return {'ok':False,'state':'needs_reconcile',
                    'new_dispatch':False,'safe_to_auto_retry':False,
                    'requires_reconciliation':True}
        changed=conn.execute("""UPDATE personal_email_handoff_intents
            SET state='prepared',changed_at=?
            WHERE email_id=? AND state='in_flight' AND remote_msgid IS NULL
              AND sales_owner_user_id=? AND mailbox_account_id=?
              AND approved_content_hash=? AND send_at_beijing=?""",
            (now_str(),email_id,uid,row['mailbox_account_id'],
             h['approved_content_hash'],h['send_at_beijing'])).rowcount
        if changed!=1:
            raise HTTPException(409,'交接准备状态已被并发修改')
        return {'ok':False,'state':'prepared','new_dispatch':False,
                'remote_post_attempted':False,'email_sent':False,
                'safe_to_auto_retry':False,
                'retry_after_transport_recovers':True}
    return DB._tx(database,work)


def _settle(database,uid,email_id,remote,*,posted=None):
    def work(conn):
        row,h=_current(conn,uid,email_id)
        job=remote.get("job") if remote.get("found") else {}
        expected={"email_id":email_id,"request_hash":h["approved_content_hash"],
                  "send_at_beijing":h["send_at_beijing"]}
        pending=CONTRACT.exact_pending(job or {},expected)
        # The physical scheduler may claim/send between 4193's POST and
        # 4180's GET. A signed immutable queue receipt still proves durable
        # acceptance, but emphatically NOT SMTP delivery or Sent archiving.
        progressed=(UNIFIED.selected(conn,uid,email_id)
            and job.get('ok') is True and job.get('external_id')==email_id
            and job.get('request_hash')==expected['request_hash']
            and job.get('send_at_beijing')==expected['send_at_beijing']
            and job.get('mode')=='scheduled'
            and job.get('status') in ('sending','sent','sent_archive_failed',
                                      'delivery_unconfirmed')
            and isinstance(job.get('msgid'),str) and bool(job['msgid']))
        if h["state"]=="accepted":
            if ((pending or progressed)
                and job.get("msgid")==h["remote_msgid"]):
                return {"ok":True,"state":"accepted","new_dispatch":False,
                        "requires_delivery_reconciliation":bool(progressed),
                        "safe_to_auto_retry":False}
            return {"ok":False,"state":"accepted","new_dispatch":False,
                    "safe_to_auto_retry":False,"requires_delivery_reconciliation":True}
        if h["state"] not in ("in_flight","needs_reconcile"):
            raise HTTPException(409,"不能从未发起的意图确认远端入队")
        accepted=pending or progressed
        # A wrong or missing ACK never authorizes a local accepted transition.
        if posted and posted.get("ok") and posted.get("msgid")!=job.get("msgid"):
            accepted=False
        if not accepted:
            # A successful signed 4193 GET returning NOT_FOUND is a
            # read-only reconciliation, not another enqueue POST. Once
            # needs_reconcile is durable, never refresh changed_at on a
            # no-op query: rearm's two-minute in-flight quiet period must
            # measure the last REAL claim/transition, not how recently
            # the operator or background checker looked at the receipt.
            if h["state"]!="needs_reconcile":
                conn.execute("""UPDATE personal_email_handoff_intents
                     SET state='needs_reconcile',changed_at=?
                     WHERE email_id=? AND state=?""",
                     (now_str(),email_id,h["state"]))
            return {"ok":False,"state":"needs_reconcile","new_dispatch":False,
                    "safe_to_auto_retry":False,"requires_reconciliation":True}
        if row["status"]!="approved" or h["remote_msgid"]:
            raise HTTPException(409,"远端已排程，但原邮件状态不允许首次确认")
        stamp=now_str()
        updated=conn.execute("""UPDATE email_outbox SET
             status='scheduled',scheduled_at=?,updated_at=?,
             transport_job_account_id=?,email_mcp_msgid=?
             WHERE id=? AND sales_owner_user_id=? AND status='approved'
               AND approved_content_hash=? AND email_mcp_msgid IS NULL""",
             (stamp,stamp,row["mailbox_account_id"],job["msgid"],
              email_id,uid,h["approved_content_hash"])).rowcount
        if updated!=1:raise HTTPException(409,"原邮件状态已被并发修改")
        changed=conn.execute("""UPDATE personal_email_handoff_intents
              SET state='accepted',remote_msgid=?,changed_at=?
              WHERE email_id=? AND state=? AND remote_msgid IS NULL""",
              (job["msgid"],stamp,email_id,h["state"])).rowcount
        if changed!=1:raise HTTPException(409,"持久意图被并发修改")
        return {"ok":True,"state":"accepted","remote_msgid":job["msgid"],
                "new_dispatch":False,"safe_to_auto_retry":False,"email_sent":False,
                "requires_delivery_reconciliation":bool(progressed)}
    return DB._tx(database,work)

def reconcile(database,uid,email_id,*,transport=None,receipt_key=None):
    _gate()
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        row,h=_current(conn,uid,email_id)
        if h["state"] not in ("in_flight","needs_reconcile","accepted"):
            raise HTTPException(409,"尚无需要对账的个人邮件")
    try:remote=_read(database,uid,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            OSError,sqlite3.Error):
        return _mark_unknown(database,uid,email_id)
    return _settle(database,uid,email_id,remote)


def rearm_after_verified_absence(database,uid,email_id,approved_hash,*,
                                confirmed_by_owner=False,transport=None,
                                receipt_key=None,runtime_root=None):
    """Explicit owner recovery; NEVER automatic replay of an ambiguous POST.

    Signed 4193 NOT_FOUND is necessary but insufficient: also prove that the
    append-only v2 queue predates the ambiguous intent, has retained its
    immutable identity, and contains no job for this exact email ID.
    Nothing in this operation sends, enqueues, approves or changes MIME.
    A separate subsequent owner click is required to submit a schedule.
    """
    _gate()
    if confirmed_by_owner is not True:
        raise HTTPException(409,'必须由本人明确确认恢复，不能后台自动重试')
    if not isinstance(approved_hash,str) or len(approved_hash)!=64 or any(
        digit not in '0123456789abcdef' for digit in approved_hash):
        raise HTTPException(409,'审批版本摘要无效')
    database=Path(database).resolve()
    root=Path(runtime_root or Path(__file__).resolve().parents[1]/'runtime')
    beijing=ZoneInfo('Asia/Shanghai')
    with closing(sqlite3.connect(database.as_uri()+'?mode=ro',
                                uri=True,timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        row,h=_current(conn,uid,email_id)
        if (not UNIFIED.selected(conn,uid,email_id)
                or h['state']!='needs_reconcile' or h['remote_msgid']
                or row['status']!='approved' or row['content_hash']!=approved_hash
                or row['approved_content_hash']!=approved_hash
                or row.get('email_mcp_msgid') or row.get('smtp_message_id')
                or row.get('sent_at') or row.get('crm_event_id')
                or row.get('delivery_status')):
            raise HTTPException(409,'此邮件没有足够证据支持恢复旧定时交接')
        try:
            created=datetime.fromisoformat(str(h['created_at']))
            changed=datetime.fromisoformat(str(h['changed_at']))
            planned=datetime.fromisoformat(str(row['send_at_beijing']).replace('T',' '))
        except (TypeError,ValueError) as exc:
            raise HTTPException(409,'原排程时间证据无效') from exc
        now=datetime.now(beijing).replace(tzinfo=None)
        if (created.tzinfo is not None or changed.tzinfo is not None
                or planned.tzinfo is not None
                or changed>now-timedelta(minutes=2)
                or planned<=now+timedelta(minutes=1)):
            raise HTTPException(409,'请等待交接请求完全结束，并确认发送时间仍在未来')
        if HOURS.plan_errors(conn,row,'schedule'):
            raise HTTPException(409,'客户工作时间或发送门禁已变化')
        descriptor=HUB.inspect_readonly(database,uid,row['mailbox_account_id'])
        spec=RUNTIME.spec_for(descriptor,root)
        queue=spec.queue_path
        if RUNTIME._unsafe_path(queue):
            raise HTTPException(409,'个人排程队列存储路径不安全')

        def snapshot():
            try:
                st=queue.stat(follow_symlinks=False)
                born=getattr(st,'st_birthtime',None)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid()
                        or stat.S_IMODE(st.st_mode)&0o077 or not born
                        or datetime.fromtimestamp(born,beijing).replace(
                            tzinfo=None)>created):
                    raise ValueError('New or unsafe queue cannot prove prior absence')
                with closing(sqlite3.connect(queue.resolve().as_uri()+'?mode=ro',
                                             uri=True,timeout=6)) as q:
                    q.execute('PRAGMA query_only=ON')
                    if q.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                        raise ValueError('Queue integrity not proven')
                    ids=q.execute('''SELECT slot,account_id,owner_user_id,sender,
                                  dispatch_enabled,schema_version
                                  FROM m673_queue_identity LIMIT 2''').fetchall()
                    if ids!=[(
                        HUB._slot(spec.account_id,spec.sender),
                        spec.account_id,uid,spec.sender,1,2)]:
                        raise ValueError('Not the original immutable v2 queue')
                    if q.execute('SELECT 1 FROM outbox WHERE external_id=?',
                                 (email_id,)).fetchone():
                        raise ValueError('Remote queue holds this email')
                return st.st_dev,st.st_ino,born
            except (OSError,sqlite3.Error,ValueError) as exc:
                raise HTTPException(409,'无法证明原队列完整且未曾入队') from exc
        original=snapshot()
        try:
            remote=_read(database,uid,email_id,transport=transport,
                         receipt_key=receipt_key)
        except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
                OSError,sqlite3.Error) as exc:
            raise HTTPException(409,'4193 签名回执不可用，禁止恢复排程') from exc
        if (remote.get('ok') is not True or remote.get('found') is not False
                or remote.get('status')!='not_found'):
            raise HTTPException(409,'4193 未证明该编号没有持久排程，禁止恢复')
        if snapshot()!=original:
            raise HTTPException(409,'核验期间个人队列已更换，禁止恢复')

    def work(conn):
        row,h=_current(conn,uid,email_id)
        if (h['state']!='needs_reconcile' or h['remote_msgid']
                or row['status']!='approved' or row['content_hash']!=approved_hash
                or row['approved_content_hash']!=approved_hash
                or row.get('email_mcp_msgid') or row.get('smtp_message_id')
                or row.get('sent_at') or row.get('crm_event_id')
                or row.get('delivery_status')):
            raise HTTPException(409,'核验期间原邮件状态已变化')
        if snapshot()!=original:
            raise HTTPException(409,'恢复前个人队列身份已变化')
        changed=conn.execute('''UPDATE personal_email_handoff_intents
            SET state='prepared',changed_at=? WHERE email_id=?
              AND state='needs_reconcile' AND remote_msgid IS NULL
              AND sales_owner_user_id=? AND approved_content_hash=?''',
            (now_str(),email_id,uid,approved_hash)).rowcount
        if changed!=1:
            raise HTTPException(409,'排程交接已被并发修改')
        AUDIT.log_change(conn,'personal_email_handoff_intents',email_id,
                         'state','needs_reconcile','prepared',
                         reason='本人确认：4193 签名 NOT_FOUND + 原有 v2 持久队列无此编号，重新允许人工排程',
                         actor=uid,evidence={
                             'signed_receipt_not_found':True,
                             'append_only_queue_identity_checked':True,
                             'original_queue_predates_intent':True,
                             'remote_post_sent_by_this_operation':False,
                             'smtp_send_attempted_by_this_operation':False,
                             'approved_hash':approved_hash})
        return {'ok':True,'state':'prepared','email_id':email_id,
                'remote_not_found_verified':True,'manual_second_confirmation_required':True,
                'new_dispatch':False,'email_sent':False,
                'safe_to_auto_retry':False}
    return DB._tx(database,work)

def dispatch_once(database,uid,email_id,*,transport=None,
                  receipt_key=None,enqueue_key=None):
    """Single-use claim. Any second call reads the remote; NEVER re-POSTs."""
    _gate()
    def claim(conn):
        row,h=_current(conn,uid,email_id)
        if h["state"]!="prepared":
            return False
        if row["status"]!="approved":
            raise HTTPException(409,"只能交接未入队的原版个人邮件")
        hours=HOURS.plan_errors(conn,row,"schedule")
        if hours:raise HTTPException(409,"；".join(hours[:8]))
        try:
            payload=EOS.mcp_payload(row,include_schedule_time=True,conn=conn)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        # Do not freeze Iris into a generic CRM-approved mail handoff. The
        # immutable sender is the exact per-owner channel account.
        mail=MAIL.bound_mailbox(conn,uid,row["mailbox_account_id"])
        payload["expected_sender"]=mail["address_normalized"]
        PROOF.verify(conn,payload,mode="schedule")
        count=conn.execute("""UPDATE personal_email_handoff_intents
              SET state='in_flight',changed_at=?
              WHERE email_id=? AND state='prepared' AND remote_msgid IS NULL""",
              (now_str(),email_id)).rowcount
        if count!=1:raise HTTPException(409,"重复交接请求被拦截")
        return payload
    payload=DB._tx(database,claim)
    if payload is False:
        return reconcile(database,uid,email_id,transport=transport,receipt_key=receipt_key)
    try:prior=_read(database,uid,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            OSError,sqlite3.Error):
        # No 4193 enqueue POST has been attempted in this claim.
        return _unattempted_receipt_failure(database,uid,email_id)
    if prior.get("found"):
        return _settle(database,uid,email_id,prior)
    if prior.get("status")!="not_found":
        return _mark_unknown(database,uid,email_id)
    try:
        with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                    uri=True,timeout=7)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            posted=(UNIFIED.enqueue(conn,uid,email_id,payload,
                       transport=transport,key=enqueue_key)
                    if UNIFIED.selected(conn,uid,email_id) else
                    CLIENT.post(conn,uid,email_id,payload,
                       transport=transport,key=enqueue_key))
    except (CLIENT.PrivateEnqueueError,UNIFIED.Step4TransportDenied,
            OSError,sqlite3.Error):
        posted={"ok":False,"status":"needs_reconcile"}
    try:verified=_read(database,uid,email_id,transport=transport,receipt_key=receipt_key)
    except (READER.PrivateJobReadError,UNIFIED.Step4TransportDenied,
            OSError,sqlite3.Error):
        return _mark_unknown(database,uid,email_id)
    return _settle(database,uid,email_id,verified,posted=posted)
