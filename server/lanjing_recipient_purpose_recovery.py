"""Recover confirmed withdrawn first touches with an ineligible recipient.

Use the existing bounded contact recovery worker, not a second queue or a
fabricated QEV Invalid. Keep the withdrawn original and its review-only
successor until a separately verified new draft can replace it atomically.
"""
import json
import sales_recipient_policy as POLICY
from db import now_str

REASON="recipient_business_purpose_ineligible"
ACTOR="recipient_purpose_recovery"

def source(conn,mail,*,repository=None):
    """Only a receipt-confirmed, unsent, same-owner cancellation successor."""
    if repository is not None and repository.conn is not conn:raise ValueError("Purpose evidence connection mismatch")
    if (mail.get("status")!="awaiting_approval" or
        mail.get("approval_status")!="awaiting_approval" or
        any(mail.get(k) for k in ("approved_at","approved_content_hash",
            "scheduled_at","sent_at","smtp_message_id","email_mcp_msgid",
            "crm_event_id","reply_to_inbound_id","in_reply_to","message_id","cc"))
        or str(mail.get("references_json") or "[]") not in ("[]","null")
        or not mail.get("contact_id") or not mail.get("task_id")
        or not POLICY.errors(conn,mail,repository=repository)):
        return None
    try:meta=json.loads(mail.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):return None
    if not isinstance(meta,dict) or meta.get("restored_personal_cancelled_schedule") is not True:
        return None
    from multi_sales_original_draft_m632 import _has_personal_handoff
    import email_outbox_service as EOS
    if (repository.has_handoff(mail["id"]) if repository else _has_personal_handoff(conn,mail["id"])) or EOS.compute_content_hash(mail)!=mail["content_hash"]:
        return None
    old=repository.parent(meta.get("supersedes_email_id")) if repository else conn.execute("SELECT * FROM email_outbox WHERE id=?",(meta.get("supersedes_email_id"),)).fetchone()
    if not old:return None
    old=dict(old)
    if (old["status"]!="cancelled" or old["approval_status"]!="revoked"
        or any(old.get(k) for k in ("sent_at","smtp_message_id","crm_event_id"))
        or any(old.get(k)!=mail.get(k) for k in ("customer_id","contact_id",
             "task_id","sales_owner_user_id","mailbox_account_id","to_addr"))
        or not old.get("email_mcp_msgid")):return None
    h=repository.handoff(old["id"]) if repository else conn.execute("SELECT state,remote_msgid,sales_owner_user_id,mailbox_account_id FROM personal_email_handoff_intents WHERE email_id=?",(old["id"],)).fetchone()
    if not h or h["state"]!="cancelled" or h["remote_msgid"]!=old["email_mcp_msgid"] or h["sales_owner_user_id"]!=old["sales_owner_user_id"] or h["mailbox_account_id"]!=old["mailbox_account_id"]:return None
    return old

def eligible(conn,mail,*,repository=None):
    old=source(conn,mail,repository=repository)
    if not old:return False
    c=repository.customer(mail["customer_id"]) if repository else conn.execute("SELECT * FROM customers WHERE id=?",(mail["customer_id"],)).fetchone()
    t=repository.task(mail["task_id"],mail["customer_id"]) if repository else conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",(mail["task_id"],mail["customer_id"])).fetchone()
    if (not c or c["status"]!="待开发" or c["excluded"] or c["merged_into"]
        or c["owner_user_id"]!=mail["sales_owner_user_id"] or not t
        or t["status"]!="open" or t["task_type"]!="first_touch" or t["is_send"]
        or t["claimed_by"] or t["lease_until"]):return False
    if (repository.other_send_task(c["id"],t["id"]) if repository else conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND id<>? AND status='open' AND is_send=1 LIMIT 1",(c["id"],t["id"])).fetchone()):return False
    if (repository.other_whatsapp(c["id"]) if repository else conn.execute("SELECT 1 FROM whatsapp_outbox WHERE customer_id=? AND status NOT IN ('cancelled','failed') LIMIT 1",(c["id"],)).fetchone()):return False
    import lanjing_initial_outreach_service as FIRST
    if FIRST._has_touch(conn,c["id"],repository=repository) or FIRST._has_customer_inbound(conn,c["id"],repository=repository.qev_repo if repository else None):return False
    if (repository.other_email(c["id"],mail["id"]) if repository else conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>? AND status NOT IN ('cancelled','failed') LIMIT 1",(c["id"],mail["id"])).fetchone()):return False
    trial=repository.trial(c["id"]) if repository else conn.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(c["id"],)).fetchone()
    if trial and (trial["stage"]!="awaiting_approval" or trial["outbox_id"]!=mail["id"] or trial["contact_id"]!=mail["contact_id"]):return False
    ct=repository.contact(mail["contact_id"],c["id"]) if repository else conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(mail["contact_id"],c["id"])).fetchone()
    if not ct or str(ct["email"] or "").strip().lower()!=str(mail["to_addr"]).strip().lower():return False
    return True

def current(conn,job,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Purpose evidence connection mismatch")
    if job["verification_reason"]!=REASON:return None
    for r in (repository.current(job) if repository else conn.execute("SELECT * FROM email_outbox WHERE customer_id=? AND contact_id=? AND status='awaiting_approval' AND lower(trim(to_addr))=?",(job["customer_id"],job["failed_contact_id"],job["failed_email"]))):
        m=dict(r)
        if m.get("review_held_at") and eligible(conn,m,repository=repository):return m
    return None

def seed(conn,*,limit=100,customer_ids=None,repository=None):
    import lanjing_qev_contact_recovery as R
    import services as S
    if repository is not None and repository.conn is not conn:raise ValueError("Purpose seed connection mismatch")
    import database_access as DB_ACCESS
    if repository is None:
        R.ensure_schema(conn)
        if not DB_ACCESS.table_exists(conn,"personal_email_handoff_intents"):return 0
    rows=repository.seed_rows() if repository else conn.execute("""SELECT * FROM email_outbox WHERE status='awaiting_approval'
        AND ai_metadata_json LIKE '%restored_personal_cancelled_schedule%'
        ORDER BY created_at,id""").fetchall()
    count=0
    for raw in rows:
        if count>=limit:break
        m=dict(raw)
        if customer_ids is not None and m["customer_id"] not in customer_ids:continue
        if repository:
            locked=repository.lock_candidate(m)
            if not locked:continue
            m=dict(locked)
        if not eligible(conn,m,repository=repository):continue
        addr=m["to_addr"].strip().lower()
        # Do not reset an existing recovery, its budget, or a human decision.
        if (repository.existing(m["customer_id"],addr) if repository else conn.execute("SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=? AND failed_email=?",(m["customer_id"],addr)).fetchone()):continue
        if (repository.active(m["customer_id"]) if repository else conn.execute("""SELECT 1 FROM crm_contact_recovery_jobs WHERE customer_id=?
            AND state NOT IN ('completed','closed','needs_human','awaiting_approval')""",(m["customer_id"],)).fetchone()):continue
        stamp=now_str()
        if not m.get("review_held_at"):
            n=repository.hold(m,stamp) if repository else conn.execute("""UPDATE email_outbox SET review_held_at=?,updated_at=?
                WHERE id=? AND status='awaiting_approval' AND approval_status='awaiting_approval'
                AND content_hash=? AND review_held_at IS NULL""",(stamp,stamp,m["id"],m["content_hash"])).rowcount
            if n!=1:continue
            S.log_change(conn,"email_outbox",m["id"],"review_held_at",None,stamp,reason=POLICY.MESSAGE,actor=ACTOR,write_row=repository.seed_audit if repository else None)
        if repository:
            cur=repository.insert_job(m,addr,stamp,REASON)
            job_id=cur
        elif DB_ACCESS.db_dialect(conn)=="postgresql":
            job_id=int(conn.execute("""INSERT INTO crm_contact_recovery_jobs
                (customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,
                 verification_reason,state,last_reason,next_worker_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'pending',?,?,?,?) RETURNING id""",
                (m["customer_id"],m["sales_owner_user_id"],m["contact_id"],addr,stamp,REASON,REASON,stamp,stamp,stamp)).fetchone()[0])
        else:
            cur=conn.execute("""INSERT INTO crm_contact_recovery_jobs
                (customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,
                 verification_reason,state,last_reason,next_worker_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'pending',?,?,?,?)""",
                (m["customer_id"],m["sales_owner_user_id"],m["contact_id"],addr,stamp,REASON,REASON,stamp,stamp,stamp))
            job_id=cur.lastrowid
        R._event(conn,job_id,None,"pending",REASON+":"+m["id"],repository=repository.qev_repo if repository else None)
        before=dict(repository.seed_task(m["task_id"]) if repository else conn.execute("SELECT * FROM tasks WHERE id=?",(m["task_id"],)).fetchone())
        changes={"processing_state":"needs_contact_replacement","kind":"waiting","next_worker_at":None,
                 "note":(before.get("note") or "")+"\n【收件人用途恢复】"+m["id"]+"；旧排程已撤回，重新研究并核验新联系人；仍须人工审批。",
                 "updated_at":stamp}
        if repository:
            if repository.update_seed_task(m,changes)!=1:raise RuntimeError("Purpose seed task changed")
            for k,v in changes.items():
                S.log_change(conn,"tasks",m["task_id"],k,before.get(k),v,reason=REASON,actor=ACTOR,write_row=repository.seed_audit)
        else:
            conn.execute("UPDATE tasks SET "+",".join(k+"=?" for k in changes)+" WHERE id=? AND status='open'",(*changes.values(),m["task_id"]))
            S.log_changes(conn,"tasks",m["task_id"],before,changes,reason=REASON,actor=ACTOR)
        count+=1
    return count

def apply_cached_mx(conn,contact,customer,*,repository=None):
    """Reuse actual QEV MX evidence for an exact first-party pending address.
    No DNS/provider call here; no lifting DNC or changing QEV verdicts.
    """
    import crm_contact_research_service as C
    import lanjing_intake_trial_service as I
    import lanjing_contact_priority as P
    import re
    if repository is not None and repository.conn is not conn:raise ValueError("MX evidence connection mismatch")
    addr=str(contact.get("email") or "").strip().lower()
    host=addr.rpartition("@")[2]
    source=str(contact.get("source") or "")
    if (contact.get("verify_result")!="待核验" or contact.get("is_do_not_send")
        or contact.get("verify_note")!=C.PENDING_VERIFY_NOTE
        or not source.startswith(C.SOURCE_PREFIX+":")
        or not C._official_source_for_domain(source.split(":",1)[1],customer.get("domain"))
        or host!=str(customer.get("domain") or "").lower().removeprefix("www.")
        or not P.cold_referral_eligible(contact)
        or I._contact_has_operator_restriction(conn,contact,repository=repository)):return contact
    excerpt=re.search(r"(?:页面摘录：|Source excerpt: )(.*?)(?:\n| / Prospect confidence:|$)",str(contact.get("notes") or ""),re.S)
    if not excerpt or not re.search(r"(?<![\w@.+-])"+re.escape(addr)+r"(?![\w@.-])",excerpt.group(1),re.I):return contact
    mx=repository.cached_mx(host,now_str(),addr) if repository else conn.execute("""SELECT d.checked_at FROM crm_qev_mx_domains d
        WHERE d.domain=? AND d.mx_status='ok' AND d.record_count>0 AND d.valid_until>?
        AND EXISTS(SELECT 1 FROM crm_qev_mx_audit a WHERE a.email=? AND a.domain=d.domain
            AND a.mx_status='ok' AND a.checked_at>=d.checked_at)""",(host,now_str(),addr)).fetchone()
    if not mx:return contact
    changes={"verify_result":"通过","email_mx":1,"verified_at":mx["checked_at"],
             "verify_note":"官网来源 + 独立 MX 通过；复用 QEV 真实 MX 审计；外发仍需人工批准"}
    n=repository.apply_mx(contact,changes,C.PENDING_VERIFY_NOTE) if repository else conn.execute("UPDATE contacts SET verify_result=?,email_mx=?,verified_at=?,verify_note=? WHERE id=? AND email=? AND verify_result='待核验' AND is_do_not_send=0 AND verify_note=?",(*changes.values(),contact["id"],contact["email"],C.PENDING_VERIFY_NOTE)).rowcount
    if n:
        import services as S
        if repository:
            for k,v in changes.items():
                S.log_change(conn,"contacts",contact["id"],k,contact.get(k),v,reason="复用同地址真实 MX 审计，不改变 QEV 结果",actor="lanjing_research_verifier",write_row=repository.audit)
        else:
            S.log_changes(conn,"contacts",contact["id"],contact,changes,reason="复用同地址真实 MX 审计，不改变 QEV 结果",actor="lanjing_research_verifier")
        return {**contact,**changes}
    return contact

def finish(conn,old,new,person):
    """Keep intake and task pointers coherent in the same atomic draft swap."""
    if not old:return
    stamp=now_str()
    trial=conn.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(old["customer_id"],)).fetchone()
    if trial:
        if trial["outbox_id"]!=old["id"]:raise RuntimeError("recipient_purpose_intake_pointer_changed")
        n=conn.execute("""UPDATE crm_intake_trial_jobs SET contact_id=?,outbox_id=?,last_error='',updated_at=?
            WHERE customer_id=? AND stage='awaiting_approval' AND outbox_id=?""",
            (person["id"],new,stamp,old["customer_id"],old["id"])).rowcount
        if n!=1:raise RuntimeError("recipient_purpose_intake_pointer_changed")
        import services as S
        S.log_change(conn,"crm_intake_trial_jobs",old["customer_id"],"recipient_purpose_replacement",old["id"],new,reason=REASON,actor=ACTOR)
    n=conn.execute("""UPDATE tasks SET processing_state='awaiting_email_approval',kind='waiting',
        is_send=0,requires_approval=1,next_worker_at=NULL,updated_at=? WHERE id=? AND status='open'""",(stamp,old["task_id"])).rowcount
    if n!=1:raise RuntimeError("recipient_purpose_task_changed")
