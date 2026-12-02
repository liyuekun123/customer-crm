"""Durable, bounded invalid-email -> buyer-contact recovery workflow.

No QEV Provider calls, AI writing, approval, 4193 enqueue or SMTP from this
module's reconciliation. Independent workers own each authorized action.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import lanjing_contact_priority as PRIORITY
import quickemailverification_service as QEV

VERSION="qev_invalid_contact_recovery_v1"
TZ=ZoneInfo("Asia/Shanghai")
MAX_ALTERNATIVES=3
MAX_RESEARCH_DELTA=3
TERMINAL={"completed","needs_human","closed"}


def nowstr():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def later(minutes=20):
    return (datetime.now(TZ)+timedelta(minutes=minutes)).strftime(
        "%Y-%m-%d %H:%M:%S")


def ensure_schema(conn):
    from database_access import db_dialect
    if db_dialect(conn) == "postgresql":
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_contact_recovery_jobs(
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       customer_id TEXT NOT NULL,
       owner_user_id TEXT NOT NULL,
       failed_contact_id TEXT NOT NULL,
       failed_email TEXT NOT NULL COLLATE NOCASE,
       verification_at TEXT NOT NULL,
       verification_reason TEXT NOT NULL,
       state TEXT NOT NULL DEFAULT 'pending',
       selected_contact_id TEXT,
       new_email_id TEXT,
       research_attempts_at_start INTEGER,
       research_calls INTEGER NOT NULL DEFAULT 0,
       candidates_checked TEXT NOT NULL DEFAULT '[]',
       draft_attempts INTEGER NOT NULL DEFAULT 0,
       last_draft_date TEXT,
       next_worker_at TEXT,
       last_reason TEXT,
       created_at TEXT NOT NULL,
       updated_at TEXT NOT NULL,
       UNIQUE(customer_id,failed_email)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_contact_recovery_events(
       id INTEGER PRIMARY KEY AUTOINCREMENT,
       recovery_id INTEGER NOT NULL,
       happened_at TEXT NOT NULL,
       old_state TEXT,
       new_state TEXT NOT NULL,
       reason TEXT NOT NULL,
       selected_contact_id TEXT,
       new_email_id TEXT,
       actor TEXT NOT NULL,
       FOREIGN KEY(recovery_id) REFERENCES crm_contact_recovery_jobs(id)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_contact_recovery_pending
                  ON crm_contact_recovery_jobs(state,next_worker_at)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_contact_recovery_events
                  ON crm_contact_recovery_events(recovery_id,id)""")


def _event(conn,job_id,old,new,reason,*,contact=None,email_id=None,repository=None):
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    repo.query("recovery_event",*(job_id,nowstr(),old,new,str(reason)[:500],contact,email_id))


def _transition(conn,job,state,reason,*,contact=None,email_id=None,
                next_due=None,checked=None,research_calls=None,repository=None):
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    old=job["state"]
    updates={"state":state,"last_reason":str(reason)[:500],
             "next_worker_at":next_due,"updated_at":nowstr()}
    if contact is not None:updates["selected_contact_id"]=contact
    if email_id is not None:updates["new_email_id"]=email_id
    if checked is not None:updates["candidates_checked"]=json.dumps(
        checked,ensure_ascii=False)
    if research_calls is not None:updates["research_calls"]=research_calls
    cursor=repo.recovery_transition(updates,job["id"],old)
    if cursor.rowcount!=1:raise RuntimeError("recovery_claim_changed")
    if (state!=old or email_id is not None or
            state in ("needs_human","research_required")):
        _event(conn,job["id"],old,state,reason,contact=contact,email_id=email_id,repository=repo)
    if state=="needs_human" and old!=state:
        import notification_service as NOTICE
        NOTICE.upsert_notification(
            conn,dedupe_key=f"qev-contact-recovery:{job['id']}",
            kind="qev_contact_recovery_needs_human",severity="warning",
            title="联系人恢复需要人工处理",
            body=("客户 "+job["customer_id"]+"；原联系人 "+
                  job["failed_contact_id"]+"；原因："+str(reason)[:220]+
                  "。不自动撤销已批准／已排程邮件，不自动发送。"),
            customer_id=job["customer_id"],repository=repo)
    elif state not in ("needs_human","retry_wait") and old=="needs_human":
        import notification_service as NOTICE
        NOTICE.resolve_notification(
            conn,f"qev-contact-recovery:{job['id']}",repository=repo)
    return {**job,**updates}


def backfill_invalid(conn,*,limit=100,repository=None):
    """P0-1: same source QEV event never creates duplicate recoveries.

    Contacts must match their CURRENT exact email; old-address audit does
    not newly block corrected recipients. Excluded customers remain visible
    in the audit but are held for HUMAN review (never researched or emailed).
    """
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    if not repo.index:
        ensure_schema(conn)
        QEV.ensure_schema(conn)
    rows=repo.query("recovery_matches",*(min(500,int(limit)),)).fetchall()
    created=0
    for row in rows:
        existing=repo.query("recovery_existing",*(row["customer_id"],row["email"])).fetchone()
        if existing:continue
        stamp=nowstr()
        halted=bool(row["excluded"] or row["merged_into"])
        state="needs_human" if halted else "pending"
        reason=("customer_excluded_or_merged_no_automatic_contact"
                if halted else "qev_invalid_contact_detected")
        cursor=repo.query("recovery_insert",*(row["customer_id"],row["owner_user_id"],row["contact_id"],
             row["email"],row["checked_at"] or stamp,
             row["reason"] or "qev_invalid",state,
             reason,None if halted else stamp,stamp,stamp))
        if cursor.rowcount:
            job_id=(cursor if repo.index else repo.query("recovery_last_id")).fetchone()[0]
            _event(conn,job_id,None,state,reason,repository=repo)
            if halted:
                import notification_service as NOTICE
                NOTICE.upsert_notification(
                    conn,dedupe_key=f"qev-contact-recovery:{job_id}",
                    kind="qev_contact_recovery_needs_human",
                    severity="warning",
                    title="QEV 无效联系人属于暂停／待核准客户",
                    body=("客户 "+row["customer_id"]+
                          " 原联系邮箱验证无效，但客户现有禁发／合并限制"
                          "优先；不会自动解除限制或开发，需人工核查。"),
                    customer_id=row["customer_id"],repository=repo)
            created+=1
    return {"created":created,"matched":len(rows),"sent":False,
            "approved":False,"provider_called":False}


def _hard_bounced(conn,address,*,repository=None):
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    return bool(repo.query("recovery_hard_bounce",*(address,)).fetchone())


def _candidate_rows(conn,job,*,repository=None,evidence=None):
    """Read-only original candidate projection; not a recovery or send entry."""
    from qev_repository import QEVRepository
    from approval_evidence_repository import EvidenceRepository
    repo=repository or QEVRepository(conn)
    if repo.conn is not conn:raise ValueError("Candidate repository connection mismatch")
    # Preserve the existing trusted evidence-reader role and snapshot
    # requirement; no permission change and no independently authorized write.
    if evidence is not None and evidence.conn is not conn:raise ValueError("Recovery evidence connection mismatch")
    if evidence is None and repo.index:evidence=EvidenceRepository(conn,dialect="postgresql")
    contacts=[]
    for row in repo.query("recovery_candidates",job["customer_id"]):
        c=dict(row)
        addr=QEV.normalize(c["email"])
        if not addr or addr==job["failed_email"]:continue
        from temporary_delivery_policy import cooldown
        if cooldown(conn,addr,repository=evidence):continue
        if not PRIORITY.cold_referral_eligible(c):continue
        if _hard_bounced(conn,addr,repository=repo):continue
        # A verified fallback must have its OWN new-thread opportunity.
        # Never start another cold email to a person already on the
        # company's sent/approved/scheduled/pending email history.
        if repo.query("recovery_existing_thread",job["customer_id"],addr).fetchone():
            continue
        qev=repo.query("recovery_candidate_verdict",addr).fetchone()
        if qev and qev["status"]=="blocked" and qev["verdict"]=="invalid":
            continue
        # Require a real source and a believable recipient role. Do not
        # transform guessed, source-free addresses into qualified prospects.
        if not str(c.get("source") or "").strip():continue
        try:
            is_card=PRIORITY.original_card_route(
                conn,job["customer_id"],c,repository=evidence)
        except (sqlite3.Error,ValueError,KeyError):
            is_card=False
        contacts.append((0 if is_card else 1,PRIORITY.priority(c),c["id"],c))
    contacts.sort(key=lambda t:(t[0],t[1],t[2]))
    return [entry[-1] for entry in contacts][:MAX_ALTERNATIVES]


def _research_state(conn,customer_id,*,repository=None):
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    row=repo.query("recovery_research_state",*(customer_id,)).fetchone()
    return dict(row) if row else None


def _queue_research(conn,job):
    import lanjing_procurement_contact_research_service as RESEARCH
    RESEARCH.ensure_schema(conn)
    from qev_repository import QEVRepository
    return _queue_research_record(conn,job,repository=QEVRepository(conn))


def _queue_research_record(conn,job,*,repository):
    """Original queue bookkeeping; caller owns admitted recovery and write transaction."""
    import lanjing_procurement_contact_research_service as RESEARCH
    if repository.conn is not conn:raise ValueError("Recovery repository connection mismatch")
    state=_research_state(conn,job["customer_id"],repository=repository)
    baseline=(job["research_attempts_at_start"] if
              job["research_attempts_at_start"] is not None else
              int((state or {}).get("attempt_count") or 0))
    if job["research_attempts_at_start"] is None:
        repository.query("recovery_queue_baseline",baseline,job["id"])
        job={**job,"research_attempts_at_start":baseline}
    delta=max(0,int((state or {}).get("attempt_count") or 0)-baseline)
    if delta>=MAX_RESEARCH_DELTA:
        return _transition(conn,job,"needs_human",
                           "bounded_procurement_research_exhausted",
                           research_calls=delta,repository=repository)
    cust=repository.query("recovery_queue_customer",job["customer_id"]).fetchone()
    if not cust or cust["excluded"] or cust["merged_into"]:
        return _transition(conn,job,"needs_human",
                           "customer_inactive_or_merged",repository=repository)
    if not cust["domain"]:
        return _transition(conn,job,"needs_human",
                           "company_official_domain_not_yet_verified",repository=repository)
    stamp=nowstr()
    # Never reset a real research worker's cooldown or a previous no-buyer
    # result on every 20-minute recovery reconciliation. Only the FIRST
    # recovery activation may request the immediate research slot.
    if state and state["status"]=="running":
        return _transition(conn,job,"researching",
                           "existing_research_currently_running",
                           next_due=later(20),research_calls=delta,repository=repository)
    if (state and job["state"]=="researching"
            and state.get("next_due_at") and state["next_due_at"]>stamp):
        return _transition(conn,job,"researching",
                           "waiting_original_research_cooldown",
                           next_due=state["next_due_at"],
                           research_calls=delta,repository=repository)
    if state is None:
        repository.query("recovery_queue_new",job["customer_id"],RESEARCH.VERSION,stamp,stamp,stamp)
    elif state["status"] not in ("running",):
        repository.query("recovery_queue_existing",RESEARCH.VERSION,stamp,stamp,job["customer_id"])
    return _transition(conn,job,"researching",
                       "queued_existing_bounded_procurement_worker",
                       next_due=later(20),research_calls=delta,repository=repository)


def _existing_outbox_protection(conn,job,*,repository=None):
    """No mutation of old EML; return reason if automatic draft unsafe."""
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    mails=[dict(row) for row in repo.query("recovery_recent_mails",job["customer_id"])]
    # A new approved or sent message does not license rewriting the old
    # thread. A non-failed draft cannot safely be replaced without a signed
    # 4193 receipt; the current worker deliberately cannot modify it.
    active=[m for m in mails if m["status"] not in (
        "cancelled","failed","sent","sent_archive_failed")]
    if active:
        return "existing_unapproved_or_queued_email_requires_safe_replacement"
    # A past, fully sent thread must remain byte-for-byte untouched. A new
    # independently checked buyer may receive a distinct new first-touch,
    # but not if there is an actual inbound reply to handle instead.
    if any(m["status"] in ("sent","sent_archive_failed") for m in mails):
        import lanjing_initial_outreach_service as FIRST
        if FIRST._has_customer_inbound(conn,job["customer_id"],repository=repo):
            return "existing_customer_reply_requires_thread_review"
    return None


def advance_one(conn,job,*,evaluate_only=False):
    """P0-2/3: no AI, no SMTP, no EML writes; fully idempotent."""
    from qev_repository import QEVRepository
    repo=QEVRepository(conn)
    from temporary_delivery_policy import research_paused
    return _advance_one(conn,job,repo=repo,evidence=None,
        admit=lambda email,cid,contact:QEV.gate(conn,email,customer_id=cid,contact_id=contact,lane="qev_contact_recovery"),
        paused=lambda cid:research_paused(conn,cid),queue=lambda j:_queue_research(conn,j))


def _advance_one(conn,job,*,repo,evidence,admit,paused,queue,purpose_repository=None):
    """Shared original decision path; explicit ports for isolated PG recovery."""
    if repo.conn is not conn:raise ValueError("Recovery repository connection mismatch")
    def transition(conn,job,state,reason,**kwargs):
        return _transition(conn,job,state,reason,repository=repo,**kwargs)
    if job["state"] in TERMINAL or job["state"]=="awaiting_approval":
        return job
    current=repo.query("recovery_current",job["id"]).fetchone()
    if not current:return job
    job=dict(current)
    customer=repo.query("recovery_customer",job["customer_id"]).fetchone()
    if not customer or customer["owner_user_id"]!=job["owner_user_id"] or (
            customer["excluded"] or customer["merged_into"]):
        return transition(conn,job,"needs_human","customer_owner_or_state_changed")
    from temporary_delivery_policy import research_paused,cooldown,RECOVERY_REASON
    if paused(job["customer_id"]):
        return transition(conn,job,"needs_human","consecutive_mailbox_full_research_paused")
    import lanjing_recipient_purpose_recovery as PURPOSE
    purpose=job["verification_reason"]==PURPOSE.REASON
    if repo.index and purpose and purpose_repository is None:
        raise PermissionError("Purpose recovery requires explicit evidence and MX port")
    if purpose_repository is not None and purpose_repository.conn is not conn:
        raise ValueError("Purpose recovery connection mismatch")
    if purpose and not PURPOSE.current(conn,job,repository=purpose_repository):
        return transition(conn,job,"needs_human","recipient_purpose_source_or_customer_changed")
    temporary=job["verification_reason"]==RECOVERY_REASON
    original=repo.query("recovery_original",job["failed_email"]).fetchone()
    if temporary:
        if not cooldown(conn,job["failed_email"],repository=evidence):
            return transition(conn,job,"needs_human","mailbox_full_cooldown_ended_review_before_contact")
    elif not purpose and (not original or not (
            original["status"]=="blocked" and original["verdict"]=="invalid")):
        # QEV may reclassify the old address after a new check. Never
        # replace a pending original draft based on an obsolete Invalid.
        return transition(conn,job,"completed",
                           "original_qev_invalid_no_longer_current")
    if job["state"]=="pending":
        job=transition(conn,job,"checking_alternatives",
                        "checking_current_contact_candidates")
    selected=None
    checked=[]
    waiting=False
    for c in _candidate_rows(conn,job,repository=repo,evidence=evidence):
        if purpose:
            c=PURPOSE.apply_cached_mx(conn,c,dict(purpose_repository.customer(job["customer_id"])) if purpose_repository else dict(customer),repository=purpose_repository)
        verdict=admit(c["email"],job["customer_id"],c["id"])
        checked.append({"contact_id":c["id"],
                        "qev":verdict["reason"] or "passed"})
        fresh=repo.query("verification",QEV.normalize(c["email"])).fetchone()
        # This recovery worker never accepts an unverified address, even in
        # an isolated test runtime that disables the ordinary QEV switch.
        checked_qev=QEV.assess_cached(conn,fresh,c["email"],customer_id=job["customer_id"],contact_id=c["id"],repository=evidence)["allowed"]
        if verdict["allowed"] and checked_qev:
            # QEV technical proof must not override role/source, original
            # hard stop, or actual contact technical verification.
            import lanjing_initial_outreach_service as FIRST
            if not FIRST._contact_errors(c):
                selected=c
                break
        elif verdict["reason"] in (
                "qev_verification_pending","qev_mx_retry",
                "qev_verification_running","qev_api_key_missing",
                "qev_mx_check_running","qev_retry"):
            waiting=True
            if purpose:break  # higher-priority candidate still being verified
    if selected:
        if temporary:
            # This is a new contact, not a retry of the old conversation.
            # Owner can review the qualified alternative; no unsolicited
            # duplicate draft or automatic outreach on an already-sent thread.
            return transition(conn,job,"needs_human","mailbox_full_verified_alternative_ready",
                               contact=selected["id"],checked=checked)
        blocked=_existing_outbox_protection(conn,job,repository=repo)
        return transition(conn,job,
            "existing_email_protected" if blocked else "ready_for_draft",
            blocked or "validated_replacement_contact_ready",
            contact=selected["id"],next_due=later(20) if blocked else nowstr(),
            checked=checked)
    if waiting:
        return transition(conn,job,"verifying_email",
            "waiting_existing_contact_qev",checked=checked,next_due=later(20))
    # If all candidate addresses were invalid, or there was no evidence-
    # backed alternative, initiate independent bounded buyer discovery.
    if job["state"] not in ("researching","research_required"):
        job=transition(conn,job,"research_required",
                        "no_eligible_existing_contact",checked=checked)
    research=queue(job)
    if checked:
        repo.query("recovery_checked",json.dumps(checked,ensure_ascii=False),job["id"])
    return research


def reconcile(conn,*,limit=20,seed=True,customer_ids=None):
    """Safe sync stage for orchestrator; does not spend AI/QEV credits."""
    ensure_schema(conn)
    QEV.ensure_schema(conn)
    initiated={"created":0}
    if seed:
        import lanjing_recipient_purpose_recovery as PURPOSE
        initiated["created"]+=PURPOSE.seed(conn,customer_ids=customer_ids)
        initiated["created"]+=backfill_invalid(conn)["created"]
    from qev_repository import QEVRepository
    repo=QEVRepository(conn)
    allowed=None
    if customer_ids is not None:
        allowed=[str(x) for x in customer_ids]
        if not allowed:
            return {"created":initiated["created"],"processed":0,"items":[],
                    "sent":False,"approved":False,"ai_called":False}
    now=nowstr()
    rows=repo.recovery_due(now,max(1,min(int(limit),100)),allowed)
    results=[]
    for row in rows:
        try:
            finished=advance_one(conn,dict(row))
            results.append({"customer_id":row["customer_id"],
                            "state":finished["state"],
                            "job_id":row["id"]})
        except Exception as exc:
            # Record one owner-visible failure. Never let one corrupted
            # contact block other customers or burn paid research indefinitely.
            repo.query("recovery_retry_wait","worker_"+type(exc).__name__,later(60),nowstr(),row["id"])
            _event(conn,row["id"],row["state"],"retry_wait",
                   "worker_"+type(exc).__name__)
            results.append({"customer_id":row["customer_id"],
                            "state":"retry_wait","job_id":row["id"]})
    return {"created":initiated["created"],"processed":len(results),
            "items":results,"approved":False,"sent":False,
            "ai_called":False,"qev_called":False}


def customer_snapshot(conn,customer_id,*,event_limit=15,repository=None):
    from qev_repository import QEVRepository
    repo=repository or QEVRepository(conn)
    if not repo.query("recovery_table",*()).fetchone():return []
    jobs=[]
    for row in repo.query("recovery_snapshot",*(customer_id,)):
        job=dict(row)
        try:job["candidates_checked"]=json.loads(job["candidates_checked"] or "[]")
        except (ValueError,TypeError):job["candidates_checked"]=[]
        job["history"]=[dict(r) for r in repo.query("recovery_history",*(job["id"],min(30,event_limit)))]
        jobs.append(job)
    return jobs


def _revalidated_writing_contact(conn,job,*,repository=None):
    import lanjing_initial_outreach_service as FIRST
    if repository is not None and repository.conn is not conn:raise ValueError("Recovery writing connection mismatch")
    contact=repository.writing_contact(job) if repository else conn.execute(
        """SELECT * FROM contacts
           WHERE id=? AND customer_id=?""",
        (job["selected_contact_id"],job["customer_id"])).fetchone()
    if not contact:
        raise RuntimeError("recovery_selected_contact_no_longer_exists")
    person=dict(contact)
    addr=QEV.normalize(person.get("email"))
    if (not addr or addr==job["failed_email"]
            or not PRIORITY.cold_referral_eligible(person)
            or _hard_bounced(conn,addr,repository=repository.qev_repo if repository else None)
            or FIRST._contact_errors(person)):
        raise RuntimeError("recovery_selected_contact_no_longer_eligible")
    proof=repository.qev_repo.query("verification",addr).fetchone() if repository else conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(addr,)).fetchone()
    if not QEV.assess_cached(conn,proof,addr,customer_id=job["customer_id"],contact_id=person["id"],repository=repository.identity if repository else None)["allowed"]:
        raise RuntimeError("recovery_selected_contact_qev_not_passed")
    return person


def _old_draft_for_atomic_replacement(conn,job,*,receipt_fn=None,repository=None):
    """Verify owner, transport and absence of a remote 4193 job BEFORE AI.

    Never silently edit/resend a sent, scheduled, approved, or
    delivery-uncertain original. New recipient gets a NEW EML and thread.
    """
    import email_outbox_service as EOS
    import multi_sales_original_draft_m632 as EDIT
    import lanjing_initial_outreach_service as FIRST
    if repository is not None and repository.conn is not conn:raise ValueError("Recovery writing connection mismatch")
    if repository is not None and receipt_fn is None:raise PermissionError("Explicit isolated receipt required")
    rows=[dict(r) for r in (repository.recent_mail(job["customer_id"]) if repository else conn.execute(
        """SELECT * FROM email_outbox WHERE customer_id=?
           ORDER BY created_at DESC,id DESC LIMIT 30""",
        (job["customer_id"],)))]
    active=[m for m in rows if m["status"] not in
            ("cancelled","failed","sent","sent_archive_failed")]
    if not active:
        if rows and any(m["status"] in ("sent","sent_archive_failed")
                        for m in rows):
            if FIRST._has_customer_inbound(conn,job["customer_id"],repository=repository.qev_repo if repository else None):
                raise RuntimeError("recovery_existing_customer_reply_requires_review")
        return None
    if len(active)!=1:
        raise RuntimeError("recovery_multiple_active_mail_threads")
    old=active[0]
    from qev_delivery_policy import recovery_hold
    import lanjing_recipient_purpose_recovery as PURPOSE
    purpose=job["verification_reason"]==PURPOSE.REASON
    if purpose and not PURPOSE.current(conn,job,repository=repository):
        raise RuntimeError("recovery_original_draft_immutable_or_changed")
    if (old["contact_id"]!=job["failed_contact_id"]
        or QEV.normalize(old["to_addr"])!=job["failed_email"]
        or old["status"] not in ("draft","awaiting_approval")
        or old["approval_status"] not in ("pending","awaiting_approval",None)
        or old.get("approved_at") or old.get("approved_content_hash")
        or old.get("scheduled_at") or old.get("sent_at")
        or old.get("smtp_message_id") or old.get("email_mcp_msgid")
        or old.get("in_reply_to") or old.get("reply_to_inbound_id")
        or (old.get("review_held_at") and not purpose and not recovery_hold(conn,old["id"],repository=repository))
        or old.get("message_id")
        or old.get("references_json") not in (None,"","[]")
        or (repository.has_handoff(old["id"]) if repository else EDIT._has_personal_handoff(conn,old["id"]))
        or not old.get("task_id")
        or old["content_hash"]!=EOS.compute_content_hash(old)):
        raise RuntimeError("recovery_original_draft_immutable_or_changed")
    EDIT._mine(conn,job["owner_user_id"],old["id"],repository=repository)
    if receipt_fn is None:
        import multi_sales_step4_transport as STEP4
        receipt_fn=STEP4.receipt
    try:
        receipt=receipt_fn(conn,job["owner_user_id"],old["id"])
    except Exception:
        raise RuntimeError("recovery_signed_4193_receipt_unavailable") from None
    if (receipt.get("ok") is not True or receipt.get("found") is not False
        or receipt.get("status")!="not_found"
        or receipt.get("email_id")!=old["id"]):
        raise RuntimeError("recovery_remote_queue_not_confirmed_absent")
    return old


def _recovery_draft_payload(job,person,old,sender,subject,body,provider,diagnostics,*,purpose,synthetic=False):
    """Original recovery metadata, shared by isolated PostgreSQL construction."""
    return {
        "subject":subject,"body":body,
        "sender_binding":diagnostics.get("sender_binding") or {
            k:sender[k] for k in ("user_id","mailbox_account_id",
                                  "signature_hash")},
        "provider":{"mode":provider.get("mode") if not synthetic else "codex",
                    "effective_model":provider.get("effective_model")},
        "prompt_version":VERSION,
        "audit_reason":("原联系人商务用途不适合主动开发；" if purpose else "原联系人邮箱经 QEV 判 Invalid；")+"独立核验备用收件人后，"
                       "新建澜晶待审批首封，不继承旧批准或线程",
        "metadata":{"company_id":"LANJING","workflow":VERSION,
                    ("recipient_purpose_recovery" if purpose else "qev_contact_recovery"):{
                        "job_id":job["id"],"failed_email":job["failed_email"],
                        "old_email_id":old["id"] if old else None,
                        "selected_contact_id":person["id"]},
                    "copy_origin":"ai_provider","new_recipient_new_thread":True,
                    "human_approval_required":True,
                    "cadence_days_after_actual_send":[7,15,30]}}


def write_ready_one(conn,job,*,author=None,create_fn=None,receipt_fn=None):
    """P0-4/5: generate a human-review-only fresh thread or roll back all.

    The injected author/create/receipt are for synthetic E2E tests only.
    Production uses existing V3 first-touch AI, original immutable 4193
    receipt and the canonical approval-draft constructor. Never sends.
    """
    import email_outbox_service as EOS
    import lanjing_initial_outreach_service as FIRST
    import lanjing_verified_research_outreach_service as COPY
    import email_ai_provider as AIP
    import multi_sales_email_policy as SENDER
    import agent_work_service as AWS
    import services as AUDIT
    from db import IdGen

    if job["state"] not in ("ready_for_draft","existing_email_protected"):
        return {"created":False,"reason":"recovery_not_ready"}
    latest=conn.execute("SELECT * FROM crm_contact_recovery_jobs WHERE id=?",
                        (job["id"],)).fetchone()
    if not latest or latest["new_email_id"]:
        return {"created":False,"reason":"recovery_already_replaced"}
    job=dict(latest)
    import lanjing_recipient_purpose_recovery as PURPOSE
    purpose=job["verification_reason"]==PURPOSE.REASON
    if purpose and not PURPOSE.current(conn,job):
        _transition(conn,job,"needs_human","recipient_purpose_source_or_customer_changed")
        conn.commit()
        return {"created":False,"reason":"recipient_purpose_source_or_customer_changed"}
    from temporary_delivery_policy import research_paused,RECOVERY_REASON
    if research_paused(conn,job["customer_id"]) or job["verification_reason"]==RECOVERY_REASON:
        return {"created":False,"reason":"mailbox_full_research_review_required"}
    if (job["last_draft_date"]==nowstr()[:10]
            and int(job["draft_attempts"] or 0)>=1):
        return {"created":False,"reason":"one_generation_attempt_per_day"}
    customer_row=conn.execute(
        "SELECT * FROM customers WHERE id=?",(job["customer_id"],)).fetchone()
    if not customer_row:
        return {"created":False,"reason":"recovery_customer_missing"}
    customer=dict(customer_row)
    if (customer["owner_user_id"]!=job["owner_user_id"] or
        customer["excluded"] or customer["merged_into"]):
        return {"created":False,"reason":"recovery_customer_no_longer_eligible"}
    try:
        person=_revalidated_writing_contact(conn,job)
        if purpose:
            from lanjing_generic_recipient_review import before_new_cold_draft
            gate=before_new_cold_draft(conn,job["customer_id"],person["email"])
            if not gate["allowed"]:
                conn.commit()
                return {"created":False,"reason":"recipient_prewrite_research_pending","sent":False}
        old=_old_draft_for_atomic_replacement(
            conn,job,receipt_fn=receipt_fn)
        import prospect_first_touch_v3 as PFT
        import prospect_first_touch_qev as QDEP
        prior_task=None
        if not old and not PFT.outboxes(conn,job["customer_id"]):
            previous=PFT.tasks(conn,job["customer_id"])
            if previous:
                if len(previous)!=1 or not QDEP.active(previous[0]) or not QDEP._safe(conn,previous[0],customer):
                    return {"created":False,"reason":"original_first_touch_dependency_not_ready","sent":False}
                dep=QDEP.active(previous[0])
                if dep["email"]!=job["failed_email"] or dep["owner"]!=job["owner_user_id"]:
                    return {"created":False,"reason":"original_first_touch_dependency_mismatch","sent":False}
                from prospect_procurement_first_v3 import admission
                if not admission(conn,job["customer_id"],person)["allowed"]:
                    return {"created":False,"reason":"alternative_procurement_route_not_ready","sent":False}
                prior_task=previous[0]
        import approval_budget_service as BUDGET
        if not BUDGET.check(conn,"email",customer_id=job["customer_id"])["allowed"]:
            return {"created":False,"reason":"approval_cap_reached","sent":False}
        sender=SENDER.ai_sender_context(conn,job["customer_id"])
        if not sender or sender["user_id"]!=job["owner_user_id"] or (purpose and old and sender["mailbox_account_id"]!=old["mailbox_account_id"]):
            raise RuntimeError("recovery_frozen_sender_unavailable")
        # Dry-run/research cannot consume writing credits. The paid V3
        # provider is ONLY called after every recipient and 4193 gate.
        diagnostics={}
        if conn.in_transaction:
            conn.commit()
        if author is None:
            subject,body,origin=COPY._ai_first_touch_copy(
                conn,customer,person,parallel_recipient=True,
                rejection_info=diagnostics)
        else:
            subject,body,origin=author(conn,customer,person)
        if (origin!="ai_provider" or not subject or not body or
                FIRST.copy_errors(subject,body)):
            raise RuntimeError("recovery_ai_copy_"+str(origin)[:70])
        # Any provider audit emitted earlier is outside the immutable
        # old/new draft transaction. No write lock is held during inference.
        if conn.in_transaction:conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        current=dict(conn.execute(
            "SELECT * FROM crm_contact_recovery_jobs WHERE id=?",
            (job["id"],)).fetchone())
        if (current["state"]!=job["state"] or current["selected_contact_id"]!=
                job["selected_contact_id"] or current["new_email_id"]):
            raise RuntimeError("recovery_job_changed_before_draft")
        person=_revalidated_writing_contact(conn,current)
        if purpose and not PURPOSE.current(conn,current):
            raise RuntimeError("recovery_original_draft_immutable_or_changed")
        if old:
            original=conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(old["id"],)
            ).fetchone()
            original=dict(original) if original else None
            if (not original or original["content_hash"]!=old["content_hash"]
                    or original["updated_at"]!=old["updated_at"]
                    or original["status"]!=old["status"]
                    or original["approved_at"] or original["scheduled_at"]
                    or original["sent_at"]):
                raise RuntimeError("recovery_original_changed_before_atomic_swap")
            replaced=conn.execute(
                """UPDATE email_outbox
                   SET status='cancelled',approval_status='revoked',
                       approved_content_hash=NULL,approved_at=NULL,
                       approved_by=NULL,updated_at=?
                   WHERE id=? AND status=? AND content_hash=?
                     AND updated_at=? AND approved_at IS NULL
                     AND scheduled_at IS NULL AND sent_at IS NULL
                     AND smtp_message_id IS NULL
                     AND email_mcp_msgid IS NULL""",
                (nowstr(),old["id"],old["status"],old["content_hash"],
                 old["updated_at"])).rowcount
            if replaced!=1:raise RuntimeError("recovery_original_cas_failed")
            task_id=old["task_id"]
        elif prior_task:
            current_task=conn.execute("SELECT * FROM tasks WHERE id=?",(prior_task["id"],)).fetchone()
            if not current_task or current_task["note"]!=prior_task["note"] or not QDEP.active(current_task) or not QDEP._safe(conn,current_task,customer):
                raise RuntimeError("recovery_original_task_changed")
            task_id=prior_task["id"]
        else:
            task_id=IdGen(conn,"tasks","TSK").next()
            stamp=nowstr()
            conn.execute(
                """INSERT INTO tasks(
                    id,customer_id,action,due_date,kind,priority,status,
                    is_send,task_type,processing_state,requires_approval,
                    note,created_at,updated_at)
                   VALUES(?,?,?,?,'waiting','B','open',0,
                          'first_touch','awaiting_email_approval',1,
                          ?,?,?)""",
                (task_id,job["customer_id"],
                 "审核已验证的新采购联系人开发信",stamp,
                 "QEV 无效收件人恢复；由原有三层 AI Writer 起草；"
                 "新联系人独立首封，需要本人审核，严禁自动发送",stamp,stamp))
        provider=AIP.provider_status()
        draft=_recovery_draft_payload(job,person,old,sender,subject,body,provider,diagnostics,purpose=purpose,synthetic=author is not None)
        created=(create_fn(conn,customer,person,task_id,draft)
                 if create_fn else AWS._create_email_draft(
                     conn,customer,person,task_id,person["id"],
                     "not_contacted",draft,
                     actor="lanjing_qev_contact_recovery"))
        if not created or not created.get("created"):
            raise RuntimeError("recovery_draft_guard_"+str(
                (created or {}).get("blocked") or "not_created")[:90])
        new_id=created["outbox_id"]
        newrow=conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(new_id,)).fetchone()
        if not newrow:
            raise RuntimeError("recovery_new_draft_not_persisted")
        mail=dict(newrow)
        if (mail["customer_id"]!=job["customer_id"] or
            mail["contact_id"]!=person["id"] or
            QEV.normalize(mail["to_addr"])!=QEV.normalize(person["email"]) or
            mail["status"]!="awaiting_approval" or
            mail["approved_at"] or mail["scheduled_at"] or mail["sent_at"] or
            mail.get("in_reply_to") or mail.get("reply_to_inbound_id") or
            mail.get("message_id") or
            mail.get("references_json") not in (None,"","[]") or
            EOS.compute_content_hash(mail)!=mail["content_hash"]):
            raise RuntimeError("recovery_new_draft_integrity_failed")
        if create_fn is None:
            # For real production creation, reuse every existing factual,
            # sender, scheduling, source and approval validation. Synthetic
            # fixtures validate the same immutable state assertions above,
            # without generating fake business evidence.
            errors=(FIRST.approval_errors(conn,mail)
                    + EOS.outbound_closing_errors(mail,conn=conn)
                    + EOS.mandatory_ai_source_errors(mail,conn))
            if errors:
                raise RuntimeError("recovery_new_draft_business_checks_failed")
        if prior_task:
            dep=QDEP.active(prior_task)
            payload={**dep,"state":"draft_created","reason":"verified_alternative_draft","contact_id":person["id"],"email":QEV.normalize(person["email"])}
            conn.execute("UPDATE tasks SET processing_state='awaiting_email_approval',kind='waiting',is_send=0,requires_approval=1,next_worker_at=NULL,note=note||char(10)||?,updated_at=? WHERE id=? AND status='open'",(QDEP.PREFIX+json.dumps(payload,ensure_ascii=False,sort_keys=True),nowstr(),task_id))
        if purpose:
            PURPOSE.finish(conn,old,new_id,person)
        _transition(conn,current,"awaiting_approval",
                    "new_independent_verified_contact_awaits_human",
                    contact=person["id"],email_id=new_id)
        if old:
            AUDIT.log_change(conn,"email_outbox",old["id"],"status",
                             old["status"],"cancelled",
                             reason=("原收件人商务用途不适合；" if purpose else "QEV Invalid 原收件人；")+"4193 签名回执证明无远端任务；"
                                    "新待审稿 "+new_id+" 原子创建成功，旧正文留档",
                             actor="qev_contact_recovery_worker")
        AUDIT.log_change(conn,"email_outbox",new_id,"created",None,
                         "awaiting_approval",reason=("收件人商务用途恢复；" if purpose else "QEV 无效邮箱恢复；")+
                         "新联系人独立首封，仍需要人工审批",
                         actor="qev_contact_recovery_worker")
        conn.commit()
        return {"created":True,"new_email_id":new_id,
                "old_email_id":old["id"] if old else None,
                "approved":False,"scheduled":False,"sent":False}
    except Exception as exc:
        conn.rollback()
        reason=str(exc)[:180] if isinstance(exc,RuntimeError) else (
            "recovery_"+type(exc).__name__)
        row=conn.execute(
            "SELECT * FROM crm_contact_recovery_jobs WHERE id=?",
            (job["id"],)).fetchone()
        if row and row["state"] in ("ready_for_draft",
                                  "existing_email_protected"):
            is_remote=("signed_4193" in reason or
                       "remote_queue" in reason or
                       "immutable" in reason or
                       "historical_mail" in reason or
                       "multiple_active" in reason)
            state="needs_human" if is_remote else "retry_wait"
            _transition(conn,dict(row),state,reason,
                        next_due=None if is_remote else later(24*60))
            conn.execute(
                """UPDATE crm_contact_recovery_jobs
                   SET draft_attempts=draft_attempts+1,last_draft_date=?
                   WHERE id=?""",(nowstr()[:10],job["id"]))
            conn.commit()
        return {"created":False,"reason":reason,"provider_sent":False,
                "approved":False,"scheduled":False,"sent":False}


def run_ready_drafts(*,limit=1,author=None,create_fn=None,receipt_fn=None):
    """Budgeted recovery writer; no direct approval, enqueue or SMTP.

    Unit tests call with injected fake AI/creator/4193 receipt; automatic
    production workers do not run synthetic provider calls.
    """
    from db import get_conn,_running_test_process
    import company_runtime_scope as SCOPE
    if SCOPE.active_company()!="LANJING":
        return {"created":0,"reason":"wrong_company","sent":False}
    if _running_test_process() and author is None:
        return {"created":0,"reason":"fake_author_required_in_tests",
                "sent":False}
    conn=get_conn()
    result=[]
    try:
        ensure_schema(conn)
        rows=conn.execute(
            """SELECT * FROM crm_contact_recovery_jobs
               WHERE state IN ('ready_for_draft','existing_email_protected')
                 AND selected_contact_id IS NOT NULL
                 AND new_email_id IS NULL
                 AND (last_draft_date IS NULL
                      OR last_draft_date<substr(?,1,10))
               ORDER BY created_at,id""",
            (nowstr(),)).fetchall()
        import approval_budget_service as BUDGET
        import prospect_first_touch_v3 as PFT
        import prospect_first_touch_qev as QDEP
        from prospect_procurement_first_v3 import admission
        for row in rows:
            if len(result)>=min(2,max(0,int(limit))):break
            if not BUDGET.check(conn,"email",customer_id=row["customer_id"])["allowed"]:continue
            if not PFT.outboxes(conn,row["customer_id"]):
                previous=PFT.tasks(conn,row["customer_id"])
                if previous:
                    cust=conn.execute("SELECT * FROM customers WHERE id=?",(row["customer_id"],)).fetchone()
                    if len(previous)!=1 or not QDEP._safe(conn,previous[0],cust):continue
                    dep=QDEP.active(previous[0])
                    if not dep or dep.get("email")!=row["failed_email"] or dep.get("owner")!=row["owner_user_id"]:continue
                    person=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(row["selected_contact_id"],row["customer_id"])).fetchone()
                    if not person or not admission(conn,row["customer_id"],dict(person))["allowed"]:continue
            result.append(write_ready_one(
                conn,dict(row),author=author,create_fn=create_fn,
                receipt_fn=receipt_fn))
        return {"created":sum(bool(x.get("created")) for x in result),
                "items":result,"auto_approved":False,
                "scheduled":False,"sent":False}
    finally:conn.close()
