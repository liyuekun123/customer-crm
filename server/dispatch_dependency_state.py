"""Durable scheduler dependency decisions. No schema migration or send authority."""
from __future__ import annotations
import datetime as dt, hashlib,json,sqlite3,time,traceback
from db import now_str
import services as SV

ACTOR="dispatch_dependency_state_v1"
FIELD="parallel_recipient_dependency"
ACTIVE=("draft","awaiting_approval","approved","scheduled","sending","failed","missed")
def active_task_email(conn,tid,cid):
    return conn.execute("""SELECT id,status,approval_status FROM email_outbox
       WHERE task_id=? AND customer_id=? AND status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','missed')
       AND approval_status IN ('awaiting_approval','approved') ORDER BY id LIMIT 1""",(tid,cid)).fetchone()

def reconcile_tasks(conn,limit=100):
    """Align only exact associated email tasks; retire only proven newer cadence."""
    import task_work_service as T
    import customer_cadence_service as CCS
    rows=conn.execute("""SELECT t.* FROM tasks t WHERE t.status='open'
       AND COALESCE(t.processing_state,'idle') IN ('idle','deferred','pending')
       AND (t.lease_until IS NULL OR t.lease_until='' OR t.lease_until<=?)
       AND (EXISTS(SELECT 1 FROM email_outbox e WHERE e.task_id=t.id AND e.customer_id=t.customer_id
          AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','missed')
          AND e.approval_status IN ('awaiting_approval','approved'))
        OR EXISTS(SELECT 1 FROM email_followup_generation g WHERE g.task_id=t.id
          AND g.block_reason='cadence_superseded_by_new_outbound'))
       ORDER BY t.id LIMIT ?""",(now_str(),limit)).fetchall()
    counts={"awaiting_approval":0,"superseded":0}
    for raw in rows:
        t=dict(raw);e=active_task_email(conn,t["id"],t["customer_id"])
        if e:
            # Do not interfere with live approved dispatch or user-held work.
            if e["approval_status"]!="awaiting_approval":continue
            n=conn.execute("""UPDATE tasks SET processing_state='awaiting_approval',updated_at=?
               WHERE id=? AND status='open' AND COALESCE(processing_state,'idle') IN ('idle','deferred','pending')
               AND (lease_until IS NULL OR lease_until='' OR lease_until<=?)
               AND EXISTS(SELECT 1 FROM email_outbox eo WHERE eo.id=? AND eo.task_id=tasks.id
                   AND eo.customer_id=tasks.customer_id AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','missed')
                   AND eo.approval_status='awaiting_approval')""",(now_str(),t["id"],now_str(),e["id"])).rowcount
            if n:
                SV.log_change(conn,"tasks",t["id"],"processing_state",t.get("processing_state"),"awaiting_approval",
                    reason="existing exact approval-gated outbox "+e["id"],actor=ACTOR)
                counts["awaiting_approval"]+=1
            continue
        if not T._is_cadence_task(t):continue
        m=T._CADENCE_HISTORY_RE.search(str(t.get("note") or ""))
        if not m:continue
        history=CCS._outbound_history(conn,t["customer_id"])
        if not history:continue
        old=T._dt(m.group("last"));new=T._dt(history.get("last_at"))
        # Strict newer actual send; timestamp mismatch alone is insufficient.
        if not old or not new or new<=old:continue
        if int(history.get("count") or 0)<int(m.group("count")):continue
        wid=ACTOR;rid=ACTOR+":"+t["id"]
        if T.claim_task(conn,t["id"],worker_id=wid,run_id=rid):
            # Claim holds the write transaction. Re-read live outbound
            # bindings before ending a cadence node; never cancel a draft.
            if active_task_email(conn,t["id"],t["customer_id"]) or T._approval_gate_snapshot(conn,t["id"]):
                T.release_task(conn,t["id"],worker_id=wid,run_id=rid,state=t.get("processing_state") or "idle")
                continue
            if T._retire_superseded_cadence_task(conn,t,worker_id=wid,run_id=rid):
                counts["superseded"]+=1
            else:T.release_task(conn,t["id"],worker_id=wid,run_id=rid,state=t.get("processing_state") or "idle")
    return counts

def qev_snapshot(conn,customer,contact):
    """Read current evidence only; expiry/arrival changes the decision."""
    import quickemailverification_service as Q
    if not Q.required():return None
    addr=Q.normalize(contact.get("email"))
    if not addr:return {"reason":"qev_email_syntax_invalid","fingerprint":"invalid_syntax"}
    try:
        row=conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(addr,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():raise
        return None # normal gate creates schema/intent
    if row is None:return None # normal gate durably queues
    verdict=Q.assess_cached(conn,row,addr,customer_id=customer["id"],contact_id=contact["id"])
    if verdict["allowed"]:return None
    # An existing queued/retry record must be processed by QEV itself.
    # The paid verifier, not this scanner, owns attempts and retry times.
    state=dict(row)
    reason=verdict.get("reason") or "qev_uncertain"
    audit=None
    retryable=False
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='crm_qev_api_audit'").fetchone():
        policy=Q.attempt_policy(conn,addr,row)
        audit=policy['has_attempt'];retryable=policy['retryable']
    if state["status"]=="historical_reachable":reason="historical_reachability_requires_review"
    elif reason=="qev_verification_pending" and audit and not retryable and state["status"]!="verifying":reason="qev_attempt_recorded_manual_review"
    # If there is no paid attempt and row is stale/terminal, allow normal
    # gate to repair a missing intent; do not cache an orphaned state forever.
    if reason=="qev_verification_pending" and not audit and state["status"] not in ("queued","retry","verifying","mx_checking","mx_retry"):
        return None
    fp=hashlib.sha256(json.dumps([state,contact.get("id"),contact.get("source"),contact.get("notes"),contact.get("verify_note"),verdict,reason],sort_keys=True,default=str).encode()).hexdigest()
    return {"reason":reason,"fingerprint":fp}

def historical_block(conn,customer,contact):
    from lanjing_initial_outreach_service import _facts
    from lanjing_historical_referral_intelligence import recipient_block,relationship_first_touch_block
    checked,archive=_facts(conn,customer["id"],contact.get("email") or "",require_link=False)
    return bool(recipient_block(archive,company_domain=checked.get("domain") or "",to_addr=contact.get("email") or "") or relationship_first_touch_block(conn,checked,archive,contact.get("email") or ""))

def note_dependency(conn,contact,reason,fingerprint):
    key=hashlib.sha256((str(reason)+":"+str(fingerprint)).encode()).hexdigest()
    row=conn.execute("""SELECT new_value FROM change_log WHERE entity='contacts' AND entity_id=? AND field=? AND actor=? ORDER BY id DESC LIMIT 1""",(contact["id"],FIELD,ACTOR)).fetchone()
    if row and row[0]==key:return False
    SV.log_change(conn,"contacts",contact["id"],FIELD,row[0] if row else None,key,
        reason=reason,actor=ACTOR,evidence={"customer_id":contact["customer_id"],"reason":reason})
    return True

def clear_dependency(conn,contact):
    row=conn.execute("""SELECT new_value,reason FROM change_log WHERE entity='contacts' AND entity_id=?
       AND field=? AND actor=? ORDER BY id DESC LIMIT 1""",(contact["id"],FIELD,ACTOR)).fetchone()
    if row and row["reason"]!="dependency_resolved":
        return note_dependency(conn,contact,"dependency_resolved","ready")
    return False

def followup_wait(conn,item):
    """If an earlier exact selected recipient still awaits QEV, don't enter
    the writing lane. Re-evaluate current recipient/anchor before deferring;
    changing contacts, account or thread can wake this dependency."""
    if not str(item.get("block_reason") or "").startswith(("qev_","historical_reachability_requires_review")):return False
    import email_followup_service as EFS
    import multi_sales_email_policy as SENDER
    t=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",(item["task_id"],item["customer_id"])).fetchone()
    c=conn.execute("SELECT * FROM customers WHERE id=?",(item["customer_id"],)).fetchone()
    g=conn.execute("SELECT contact_id,anchor_at FROM email_followup_generation WHERE task_id=?",(item["task_id"],)).fetchone()
    if not t or not c or not g or not g["contact_id"]:return False
    if not SENDER.native_employee_drafts_enabled():return False
    try:
        sender=SENDER.ai_sender_context(conn,item["customer_id"])
        if not sender:return False
        blocker,anchor,recipient=EFS._block_reason(conn,dict(t),dict(c),
            verified_employee_draft=True,mailbox_account_id=sender.get("mailbox_account_id"))
        if blocker or not recipient or recipient["id"]!=g["contact_id"] or anchor!=g["anchor_at"]:return False
        return qev_snapshot(conn,dict(c),recipient) is not None
    except (ValueError,KeyError,TypeError):
        return False

def error_detail(exc,phase,customer_id=None):
    from ai_mail_validation_log import safe
    frames=traceback.extract_tb(exc.__traceback__)
    return {"error":type(exc).__name__,"error_detail":safe(exc,500),"phase":phase,
        "customer_id":customer_id,"sqlite_errorcode":getattr(exc,"sqlite_errorcode",None),
        "sqlite_errorname":getattr(exc,"sqlite_errorname",None),
        "stack":[{"file":f.filename.rsplit("/",1)[-1],"line":f.lineno,"function":f.name} for f in frames[-8:]]}
def begin_immediate(conn,*,retries=1,sleep=time.sleep):
    # Retrying a failed BEGIN has no model/HTTP/SMTP side effects. Never
    # rerun a whole research task. Existing busy_timeout remains authoritative.
    for i in range(retries+1):
        try:conn.execute("BEGIN IMMEDIATE");return
        except sqlite3.OperationalError as exc:
            if conn.in_transaction or i>=retries or not any(x in str(exc).lower() for x in ("database is locked","database table is locked","database is busy")):raise
            sleep(.25*(i+1))


from contextlib import contextmanager

@contextmanager
def worker_write_transaction(conn):
    """Original SQLite Worker write boundary; retry only the failed BEGIN."""
    begin_immediate(conn)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

def repeat_incidents(conn,*,root=None,now=None,threshold=6):
    """Recent genuine attempts, not nested log rows. One stable incident key."""
    import ai_mail_validation_log as L
    import notification_service as N
    from collections import defaultdict
    from pathlib import Path
    if root is None and not L.production_enabled():return {"active":0,"groups_checked":0}
    now=now or dt.datetime.now(L.TZ)
    cutoff=now-dt.timedelta(hours=1)
    groups=defaultdict(set)
    for day in {now.date(),cutoff.date()}:
        p=Path(root or L.ROOT)/(day.strftime("%Y%m%d")+".jsonl")
        if p.is_symlink() or not p.exists():continue
        for line in p.open(encoding="utf-8"):
            try:
                x=json.loads(line);at=dt.datetime.fromisoformat(x["timestamp"])
                if not cutoff<=at<=now or x.get("stage")!="pre_provider":continue
                ident=x.get("task_id") or x.get("contact_id") or x.get("customer_id")
                reason=(x.get("reasons") or [""])[0]
                if not ident or not reason or reason.startswith(("approval_cap_reached","provider_quota_wait")):continue
                groups[(ident,reason,x.get("customer_id"))].add(x["attempt_id"])
            except (ValueError,KeyError,TypeError):continue
    incidents=[]
    for (ident,reason,cid),attempts in groups.items():
        if len(attempts)<threshold:continue
        key="dispatch-repeat:"+hashlib.sha256((ident+":"+reason).encode()).hexdigest()[:24]
        existing=conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
        if not existing or existing[0]:
            N.upsert_notification(conn,dedupe_key=key,kind="worker_transition_loop",severity="warning",
                title="写信前置条件重复执行",body=f"{ident}：1小时内同一原因 {L.safe(reason)} 重复 {len(attempts)} 次（已去重），请检查任务依赖状态。",customer_id=cid or None)
        incidents.append(key)
    for r in conn.execute("SELECT dedupe_key FROM crm_notifications WHERE dedupe_key LIKE 'dispatch-repeat:%' AND is_resolved=0").fetchall():
        if r[0] not in incidents:N.resolve_notification(conn,r[0])
    return {"active":len(incidents),"groups_checked":len(groups)}

def reconcile_empty_first_touch_receipt(conn,*,customer_id,contact_id,audit_id,receipt_id,root=None,log_root=None):
    """Engineering repair for an exact historic completed, empty draft receipt.
    Match immutable log, audit and cache; no Provider call, no outbox mutation.
    The receipt state/checksum must prove completion. No new business decision.
    """
    import re
    from pathlib import Path
    import ai_mail_validation_log as L
    import email_ai_provider as AIP
    import provider_result_receipt as R
    if not re.fullmatch(r"[a-f0-9]{20}",receipt_id):return False
    job=conn.execute("""SELECT * FROM crm_intake_trial_jobs WHERE customer_id=? AND contact_id=?
      AND stage='needs_human' AND last_error='copy_generation:provider_error' AND outbox_id IS NULL""",(customer_id,contact_id)).fetchone()
    if not job:return False
    audit=conn.execute("""SELECT * FROM provider_call_audit WHERE id=? AND customer_id=?
       AND task_name='generate_initial_outreach_v1' AND status='completed' AND receipt_id=?""",(audit_id,customer_id,receipt_id)).fetchone()
    if not audit or audit["receipt_source"] not in L.REAL_SOURCES or not audit["finished_at"]:return False
    if conn.execute("""SELECT 1 FROM provider_call_audit WHERE customer_id=? AND task_name='generate_initial_outreach_v1'
          AND started_at>? LIMIT 1""",(customer_id,audit["started_at"])).fetchone():return False
    cache=conn.execute("""SELECT * FROM provider_copy_yield WHERE customer_id=?
      AND task_name='generate_initial_outreach_v1:central_copy_gate'
      AND last_outcome='provider_error' AND reason='WriterError' AND last_attempt_at=?""",(customer_id,audit["finished_at"])).fetchone()
    if not cache:return False
    file=Path(log_root or L.ROOT)/(audit["finished_at"][:10].replace("-","")+".jsonl")
    if not file.is_file() or file.is_symlink():return False
    found=False
    for line in file.open(encoding="utf-8"):
        try:x=json.loads(line)
        except ValueError:continue
        if (x.get("customer_id")==customer_id and x.get("contact_id")==contact_id and x.get("stage")=="post_provider"
              and "provider_error" in (x.get("reasons") or [])
              and any(y.get("audit_id")==audit_id and y.get("receipt_id")==receipt_id for y in x.get("provider_receipts") or [])):
            found=True;break
    if not found:return False
    base=Path(root or (AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts"))
    dirs=[p for p in base.glob(receipt_id+"*") if p.is_dir() and not p.is_symlink() and re.fullmatch(r"[a-f0-9]{64}",p.name)]
    if len(dirs)!=1:return False
    try:
        f=dirs[0]/"receipt.json";s=dirs[0]/"state.json"
        if f.is_symlink() or s.is_symlink() or f.stat().st_size>2_000_000:return False
        raw=f.read_bytes();state=json.loads(s.read_text())
        if state.get("status")!="completed" or state.get("key")!=dirs[0].name or state.get("receipt_sha256")!=hashlib.sha256(raw).hexdigest():return False
        data=R._validate(json.loads(raw),AIP._codex_schema("generate_initial_outreach_v1"))
    except (OSError,ValueError,TypeError):return False
    if str(data.get("suggested_body") or "").strip() or str(data.get("suggested_subject") or "").strip() or not data.get("risk_flags"):return False
    # Existing task stays in human review. This migration only fixes its
    # technical reason and same-input retry classification.
    reason="copy_generation:provider_result_evidence_review:completed_receipt_empty_body"
    n=conn.execute("""UPDATE crm_intake_trial_jobs SET last_error=?,updated_at=?
      WHERE customer_id=? AND contact_id=? AND stage='needs_human' AND last_error='copy_generation:provider_error' AND outbox_id IS NULL""",(reason,now_str(),customer_id,contact_id)).rowcount
    if not n:return False
    conn.execute("""UPDATE provider_copy_yield SET last_outcome='provider_copy_rejected',
      reason='completed receipt empty draft; evidence review',next_retry_at=NULL
      WHERE customer_id=? AND task_name='generate_initial_outreach_v1:central_copy_gate'
      AND evidence_hash=? AND last_attempt_at=? AND last_outcome='provider_error'""",(customer_id,cache["evidence_hash"],cache["last_attempt_at"]))
    SV.log_change(conn,"crm_intake_trial_jobs",customer_id,"last_error",job["last_error"],reason,
      reason="checksum-verified complete model response contains no subject/body and records risks; retain review",actor=ACTOR,
      evidence={"provider_audit_id":audit_id,"receipt_id":receipt_id,"contact_id":contact_id,"no_new_provider_call":True,"risk_flags":[L.safe(x,200) for x in data["risk_flags"][:5]]})
    return True
