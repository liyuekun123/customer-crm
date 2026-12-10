"""Lanjing multi-touch review schedule, never dispatches messages.

The first follow-up is created ONLY after real SMTP success; after each actual
send, later stages may be unlocked. A new reply, bounce or account suppression
closes unsent cadence tasks. Every later email still needs separate approval.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from db import IdGen, get_conn, now_str
import services as SV
import lanjing_initial_outreach_service as FIRST
import lanjing_development_activation_service as ACT
import lanjing_pool_research_service as POOL
import luoke_business_context as LBC
import email_outbox_service as EOS
import email_reply_builder as ERB
import email_followup_service as THREAD
import cadence_policy_owner_service as CADENCE_OWNER

TYPE="lanjing_development_followup"
VERSION="lanjing-four-touch-policy-v1"
import customer_cadence_service as CCS
# One canonical schedule definition; the Lanjing path may not drift from generic.
OFFSETS=tuple(int(stage['offset_days']) for stage in CCS.STAGES if stage['task_type']=='no_reply_followup')
MAX_DRAFTS_PER_CYCLE=8
AI_RETRY_MINUTES=(30,120,360,1440)
MAX_FAILED_DRAFT_ATTEMPTS=3
RETIRED_COPY_REJECTION_REASONS=frozenset({
    "unsupported_product",
    "same_contact_followup_lacks_prior_message_reference",
})


def _stage_from_note(note):
    found=re.search(r"\[first_touch=([^;\]]+);step=([234])\]",str(note or ""))
    return (found.group(1),int(found.group(2))) if found else None


def _writer_failure_stage(exc):
    """Auditable failure class without logging raw prompts or customer copy.

    These labels are telemetry, not additional copy-rejection rules.
    """
    value=str(exc or "").lower()
    if value.startswith(("v3_context_unavailable", "v3_customer_owner_missing",
                         "invalid commercial context")):
        return "context"
    if value.startswith("three-layer factual review"):
        return "fact_review"
    if value.startswith("provider did not return") or value.startswith(
            "provider result must be"):
        return "provider_shape"
    if "thread" in value and ("subject" in value or "reply" in value):
        return "thread_contract"
    if "provider" in value or "codex" in value:
        return "provider_execution"
    return "writer_contract"


def _confirmed_email_sends(conn, customer_id,*,repository=None):
    """Only distinct SMTP-confirmed email sends can consume a stage."""
    from approval_evidence_repository import EvidenceRepository
    rows=(repository or EvidenceRepository(conn)).confirmed_sends(customer_id)
    unique={}
    for row in rows:
        unique.setdefault(str(row['smtp_message_id']).strip().lower(),dict(row))
    return sorted(unique.values(),key=lambda x:(x['sent_at'],x['id']))


def _stage_expected_due(conn, task, stage, sends=None,*,repository=None):
    """Earliest stage time from the shared D7/D15/D30 policy."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    sends=sends if sends is not None else _confirmed_email_sends(conn,task['customer_id'],repository=store)
    marker=_stage_from_note(task.get('note'))
    if not marker or len(sends)<stage-1 or sends[0]['id']!=marker[0]:
        return None
    customer=store.country(task['customer_id'])
    customer=dict(customer) if customer else {}
    # Stamped v3 tasks keep the tier x market policy that created them;
    # unstamped (pre-v3) tasks keep the legacy D7/D15/D30 offsets.
    policy=CCS.CV3.policy_for_task(task.get('note'),customer)
    first=CCS._bj_workday_target(customer,sends[0]['sent_at'],policy['offsets'][stage-2])
    previous=CCS._bj_workday_target(customer,sends[stage-2]['sent_at'],policy['gaps'][stage-2])
    return max(first,previous).strftime('%Y-%m-%d %H:%M')


def stage_validation_errors(conn, mail,*,repository=None):
    """Block stale-number or premature system cadence at approval AND dispatch."""
    tid=str(mail.get('task_id') or '')
    if not tid:
        return []
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    raw=store.purpose_task(tid)
    if not raw or raw['task_type']!=TYPE:
        return []
    task=dict(raw)
    marker=_stage_from_note(task.get('note'))
    if not marker:
        return []  # Non-system or human-authored task.
    initial_id,stage=marker
    sends=_confirmed_email_sends(conn,task['customer_id'],repository=store)
    if not sends or sends[0]['id']!=initial_id:
        return ['系统跟进任务无法匹配真实首封发件，禁止批准或发送旧草稿']
    if len(sends)>=stage:
        return [f'客户已真实发出 {len(sends)} 封邮件，当前任务却仍标为第 {stage} 封；'
                '属于跨流程重复跟进，禁止批准或发送']
    if len(sends)!=stage-1:
        return ['跟进阶段与真实已发件次数不连续，禁止批准或发送']
    due=_stage_expected_due(conn,task,stage,sends,repository=store)
    if not due:
        return ['无法核实下一次邮件的正确阶段和日期，禁止批准或发送']
    plan=str(mail.get('send_at_beijing') or '')[:16]
    if not plan or plan<due:
        return [f'第 {stage} 封跟进最早应于 {due}（北京时间）发送；'
                '当前草稿计划时间过早，需在正确节点重新生成']
    return []


def reconcile_cross_engine_consumed_stages(conn, *, dry_run=True):
    """Retire an unapproved obsolete stage when another CRM path sent it.

    Approved, scheduled, sending, human-content-edited, held and already-sent
    drafts remain untouched. A time-only edit cannot justify a duplicate stage.
    """
    report={'dry_run':bool(dry_run),'retired':[],'protected':[]}
    rows=conn.execute(
        """SELECT * FROM tasks WHERE task_type=? AND status='open'
           ORDER BY customer_id,id""",(TYPE,)
    ).fetchall()
    for raw in rows:
        task=dict(raw)
        marker=_stage_from_note(task.get('note'))
        if not marker:
            continue
        initial_id,stage=marker
        sends=_confirmed_email_sends(conn,task['customer_id'])
        if not sends or sends[0]['id']!=initial_id or len(sends)<stage:
            continue
        mails=[dict(m) for m in conn.execute(
            'SELECT * FROM email_outbox WHERE task_id=?',(task['id'],)
        ).fetchall()]
        # A stage sent through its own task is valid, not a cross-engine
        # duplicate. Keep its record so the next stage can open normally.
        if any(m['status'] in ('sent','sent_archive_failed')
               and m.get('sent_at') and m.get('smtp_message_id') for m in mails):
            continue
        unsafe=(task.get('claimed_by') or
                task.get('processing_state') in ('claimed','running','sending') or
                task.get('worker_state') in ('claimed','running') or
                any(m['status'] not in ('cancelled','failed','draft','awaiting_approval')
                    or m.get('approved_at') or m.get('scheduled_at') or
                    m.get('sent_at') or m.get('email_mcp_msgid') or
                    m.get('smtp_message_id') or m.get('review_held_at')
                    for m in mails))
        if not unsafe:
            for m in mails:
                if m['status'] not in ('draft','awaiting_approval'):
                    continue
                edited=conn.execute(
                    """SELECT 1 FROM change_log WHERE entity='email_outbox'
                       AND entity_id=? AND actor IN ('web','user')
                       AND field NOT IN ('review_held_at','send_at_beijing') LIMIT 1""",
                    (m['id'],)
                ).fetchone()
                if edited:
                    unsafe=True
                    break
        if unsafe:
            report['protected'].append({'task_id':task['id'],'reason':'human_or_dispatch_commitment'})
            continue
        report['retired'].append({
            'task_id':task['id'],'stage':stage,
            'confirmed_sends':len(sends),'drafts':[m['id'] for m in mails
                if m['status'] in ('draft','awaiting_approval')]})
        if dry_run:
            continue
        stamp=now_str()
        for m in mails:
            if m['status'] not in ('draft','awaiting_approval'):
                continue
            cur=conn.execute(
                """UPDATE email_outbox SET status='cancelled',
                   approval_status='revoked',needs_attention=0,updated_at=?,
                   error='阶段已由另一 CRM 发送流程完成；撤回重复的未审批跟进草稿'
                   WHERE id=? AND status=? AND approved_at IS NULL
                     AND scheduled_at IS NULL AND sent_at IS NULL""",
                (stamp,m['id'],m['status'])
            )
            if cur.rowcount!=1:
                raise RuntimeError('cadence_obsolete_draft_changed:'+m['id'])
            SV.log_change(conn,'email_outbox',m['id'],'status',m['status'],'cancelled',
                          reason='实际发送计数已满足本阶段；旧待审草稿撤回，不发送',
                          actor='lanjing_cadence_stage_reconcile')
        cur=conn.execute(
            """UPDATE tasks SET status='done',done_at=?,updated_at=?,
               processing_state='cadence_stage_consumed_elsewhere',
               worker_state='done',next_worker_at=NULL
               WHERE id=? AND status='open'""",(stamp,stamp,task['id'])
        )
        if cur.rowcount!=1:
            raise RuntimeError('cadence_obsolete_task_changed:'+task['id'])
        SV.log_change(conn,'tasks',task['id'],'status','open','done',
                      reason=f'经真实 SMTP 发件确认，第 {stage} 封已由其他流程发送；关闭重复旧任务',
                      actor='lanjing_cadence_stage_reconcile')
    return report


def _defer_failed_ai(conn, task, *, reason_code="followup_draft_unspecified"):
    """Cool an unsuccessful draft and retain its safe rejection reason."""
    attempt=max(0,int(task.get("attempt_index") or 0))
    if attempt+1>=MAX_FAILED_DRAFT_ATTEMPTS:
        return _halt_exhausted_ai(conn,task,reason_code=reason_code,
                                  attempt=attempt+1)
    wait=AI_RETRY_MINUTES[min(attempt,len(AI_RETRY_MINUTES)-1)]
    retry=(dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
           +dt.timedelta(minutes=wait)).strftime("%Y-%m-%d %H:%M:%S")
    safe_reason=re.sub(r"[^a-zA-Z0-9_]", "_",str(reason_code or "unspecified"))[:80]
    updated=conn.execute(
        """UPDATE tasks SET attempt_index=?,next_worker_at=?,updated_at=?
           WHERE id=? AND status='open'
             AND processing_state='awaiting_sent_followup_review'""",
        (attempt+1,retry,now_str(),task["id"]),
    ).rowcount
    if updated:
        SV.log_change(
            conn,"tasks",task["id"],"next_worker_at",task.get("next_worker_at"),retry,
            reason=f"存量客户跟进草稿未生成（{safe_reason}），第 {attempt+1} 次延期复核",
            actor="lanjing_followup_draft_worker",
            evidence={"reason_code":safe_reason,"attempt_index":attempt+1},
        )
    conn.commit()
    return retry


def _latest_followup_failure(conn, task_id):
    row=conn.execute(
        """SELECT evidence_json FROM change_log
           WHERE entity='tasks' AND entity_id=?
             AND actor='lanjing_followup_draft_worker'
           ORDER BY changed_at DESC,id DESC LIMIT 1""", (task_id,)
    ).fetchone()
    if not row:
        return "historical_retry_without_reason"
    try:
        return str(json.loads(row["evidence_json"] or "{}").get(
            "reason_code") or "unclassified")
    except (TypeError,ValueError):
        return "unclassified"


def _authorize_one_policy_repair_retry(conn, task):
    """One last natural-due retry only for an independently fixed old gate.

    A durable marker is committed BEFORE any Provider call. Interrupted or
    ambiguous calls cannot re-spend the same recovery allowance.
    """
    reason=_latest_followup_failure(conn,task["id"])
    if reason not in RETIRED_COPY_REJECTION_REASONS:
        return False
    consumed=conn.execute(
        """SELECT 1 FROM change_log WHERE entity='tasks' AND entity_id=?
             AND actor='lanjing_followup_policy_recovery' LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if consumed:
        return False
    SV.log_change(
        conn,"tasks",task["id"],"policy_retry",reason,
        "single_retry_authorized",
        reason="原固定选品白名单或英文承接短语门槛已废止；原失败记录只准自然调度补试一次",
        actor="lanjing_followup_policy_recovery",
        evidence={"old_reason":reason,"attempt_index":task.get("attempt_index"),
                  "provider_retry_limit":1},
    )
    conn.commit()
    return True


def _halt_exhausted_ai(conn, task, *, reason_code, attempt=None):
    """Stop failed drafting without another Provider call or a fake success."""
    attempts=max(0,int(attempt if attempt is not None
                        else task.get("attempt_index") or 0))
    safe_reason=re.sub(r"[^a-zA-Z0-9_]","_",str(reason_code or "unspecified"))[:80]
    changed=conn.execute(
        """UPDATE tasks SET attempt_index=?,processing_state='needs_human',
             next_worker_at=NULL,updated_at=?
           WHERE id=? AND status='open'
             AND processing_state='awaiting_sent_followup_review'""",
        (attempts,now_str(),task["id"]),
    ).rowcount
    if changed:
        SV.log_change(
            conn,"tasks",task["id"],"processing_state",
            "awaiting_sent_followup_review","needs_human",
            reason=("跟进草稿连续失败，停止重复 AI 调用；需人工检查事实/联系人/旧线程后决定"
                    "是否重新授权生成草稿"),
            actor="lanjing_followup_draft_worker",
            evidence={"reason_code":safe_reason,"attempt_index":attempts,
                      "no_provider_retry":True},
        )
        import notification_service as NS
        NS.upsert_notification(
            conn,dedupe_key="lanjing-followup-draft-exhausted:"+task["id"],
            kind="followup_draft_retry_exhausted",severity="warning",
            title="存量跟进草稿多次失败，需审核",
            body=(f"任务 {task['id']} 已失败 {attempts} 次；最后原因 "
                  f"{safe_reason}。已停止自动重试，未生成/发送邮件。"),
            customer_id=task["customer_id"],
        )
    conn.commit()
    return None


def _metadata(row):
    try:
        return json.loads(row["ai_metadata_json"] or "{}")
    except (ValueError,TypeError):
        return {}


def _stopped(conn,customer_id):
    customer,history=FIRST._facts(conn,customer_id,require_link=False)
    if FIRST._restriction_errors(customer,history):
        return True
    if (history.get("company",{}).get("legacy_customer_id")
            and not POOL._historical_research_allowed(history["company"]["legacy_customer_id"],conn=conn)):
        return True
    if FIRST._has_customer_inbound(conn,customer_id):
        return True
    import customer_cadence_service as CCS
    if CCS._has_active_opportunity(conn, customer_id):
        return True
    return bool(conn.execute(
        """SELECT 1 FROM events WHERE customer_id=?
           AND (COALESCE(bounce_addr,'')<>'' OR event_type LIKE '%退信%')
           LIMIT 1""",(customer_id,)
    ).fetchone())


def reconcile_pristine_new_thread_cadence_drafts(conn, *, limit=24):
    """CRM-owned repair: revoke broken *unapproved* replies, resume due cadence.

    A prior channel upgrade is never evidence that an Alex recipient is new.
    Revoke only untouched AI drafts that omitted RFC threading despite a
    verified same-recipient SMTP parent. The original authored draft remains
    in audit; the next normal bounded worker can generate a genuine follow-up
    for human approval. Never make a manual customer decision or send.
    """
    report={"ok":True,"revoked":[],"skipped":0,"sent":False,"approved":False}
    # Older isolated cadence test fixtures intentionally model only the
    # pre-4193 minimal outbox; no recovery should run without native fields.
    import database_access as DB_ACCESS
    columns=DB_ACCESS.table_columns(conn,"email_outbox")
    needed={"approval_status","in_reply_to","ai_metadata_json",
            "scheduled_at","email_mcp_msgid","smtp_message_id",
            "mailbox_account_id","sales_owner_user_id","content_hash"}
    if not needed.issubset(columns):
        return report
    import multi_sales_email_policy as PERSON_POLICY
    import multi_sales_sent_parent_proof as PARENT_PROOF
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.task_type=? AND t.status='open'
             AND t.processing_state='awaiting_followup_approval'
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.approved_at IS NULL AND e.scheduled_at IS NULL
             AND e.sent_at IS NULL AND e.review_held_at IS NULL
             AND e.email_mcp_msgid IS NULL AND e.smtp_message_id IS NULL
             AND TRIM(COALESCE(e.in_reply_to,''))=''
           ORDER BY e.created_at,e.id LIMIT ?""",
        (TYPE,max(1,min(int(limit),48))),
    ).fetchall()
    for raw in rows:
        mail=dict(raw)
        meta=_metadata(mail)
        if (meta.get("workflow")!=VERSION or not meta.get("is_followup")
                or not meta.get("original_sent_id")
                or meta.get("historical_referral_recipient_switch")
                or mail.get("reply_to_inbound_id")
                or not mail.get("content_hash")
                or EOS.compute_content_hash(mail)!=mail["content_hash"]):
            report["skipped"]+=1
            continue
        # Any manual change, including schedule editing, protects the draft.
        if conn.execute(
            """SELECT 1 FROM change_log WHERE entity='email_outbox'
               AND entity_id=? AND COALESCE(actor,'') NOT IN
               ('system','lanjing_cadence_thread_reconciler',
                'lanjing_cadence_stage_reconcile')
               LIMIT 1""",(mail["id"],)
        ).fetchone():
            report["skipped"]+=1
            continue
        task=conn.execute("SELECT * FROM tasks WHERE id=?",(mail["task_id"],)).fetchone()
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (mail.get("contact_id"),mail["customer_id"]),
        ).fetchone()
        if not task or not contact or not _stage_from_note(task["note"]):
            report["skipped"]+=1
            continue
        task=dict(task);contact=dict(contact)
        if (str(contact["email"] or "").strip().casefold()!=
                str(mail["to_addr"] or "").strip().casefold()
                or stage_validation_errors(conn,mail)
                or _stopped(conn,mail["customer_id"])):
            report["skipped"]+=1
            continue
        try:
            sender=PERSON_POLICY.ai_sender_context(conn,mail["customer_id"])
        except Exception:
            sender=None
        snap=meta.get("sender_binding") or {}
        if (not sender or any(sender.get(k)!=snap.get(k)
                for k in ("user_id","mailbox_account_id","signature_hash"))
                or mail.get("sales_owner_user_id")!=sender["user_id"]
                or mail.get("mailbox_account_id")!=sender["mailbox_account_id"]):
            report["skipped"]+=1
            continue
        # Use the SAME strict authenticated parent lookup as new 4193 drafts.
        parent=THREAD._linked_outbound_thread_parent(
            conn,task,contact,personal_sender=sender)
        prior=conn.execute(
            """SELECT * FROM email_outbox WHERE id=?
               AND customer_id=? AND status IN ('sent','sent_archive_failed')""",
            (meta["original_sent_id"],mail["customer_id"]),
        ).fetchone()
        if (not prior or not parent or
                parent.get("message_id")!=prior["smtp_message_id"] or
                str(prior["to_addr"] or "").strip().casefold()!=
                    str(mail["to_addr"] or "").strip().casefold()):
            report["skipped"]+=1
            continue
        if prior["mailbox_account_id"] is None and not PARENT_PROOF.verified_legacy_alex_source(
                conn,dict(prior),customer_id=mail["customer_id"],
                contact_id=mail["contact_id"],to_addr=mail["to_addr"],
                owner_user_id=sender["user_id"],
                mailbox_account_id=sender["mailbox_account_id"]):
            report["skipped"]+=1
            continue
        stamp=now_str()
        cur=conn.execute(
            """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
               error='同一发件人及收件人的真实跟进缺少原线程，自动撤回未审核 AI 草稿；重新起草待审批跟进',
               updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND scheduled_at IS NULL
                 AND sent_at IS NULL AND review_held_at IS NULL
                 AND email_mcp_msgid IS NULL AND smtp_message_id IS NULL
                 AND TRIM(COALESCE(in_reply_to,''))=''
                 AND content_hash=?""",
            (stamp,mail["id"],mail["content_hash"]),
        )
        if cur.rowcount!=1:
            raise RuntimeError("cadence_thread_draft_changed:"+mail["id"])
        cur=conn.execute(
            """UPDATE tasks SET processing_state='awaiting_sent_followup_review',
               kind='follow_up',next_worker_at=NULL,attempt_index=0,updated_at=?
               WHERE id=? AND status='open'
                 AND processing_state='awaiting_followup_approval'""",
            (stamp,task["id"]),
        )
        if cur.rowcount!=1:
            raise RuntimeError("cadence_thread_task_changed:"+task["id"])
        SV.log_change(conn,"email_outbox",mail["id"],"status",
                      "awaiting_approval","cancelled",
                      reason="CRM自动纠正4192/4193线程误判；旧草稿不批准、不发送",
                      actor="lanjing_cadence_thread_recovery")
        SV.log_change(conn,"tasks",task["id"],"processing_state",
                      "awaiting_followup_approval","awaiting_sent_followup_review",
                      reason="已验证原发送者、同一联系人和 SMTP Message-ID；恢复正确跟进起草",
                      actor="lanjing_cadence_thread_recovery")
        report["revoked"].append({"draft_id":mail["id"],"task_id":task["id"],
                                  "parent_id":prior["id"],"stage":"followup"})
    if report["revoked"]:
        conn.commit()
    return report


def reconcile(conn=None):
    own=conn is None
    conn=conn or get_conn()
    try:
        FIRST._scope(conn)
        cross_engine=reconcile_cross_engine_consumed_stages(conn,dry_run=False)
        broken_thread_recovery=reconcile_pristine_new_thread_cadence_drafts(conn)
        started=[]
        halted=[]
        for initial in conn.execute(
            """SELECT * FROM email_outbox WHERE status='sent'
               AND sent_at IS NOT NULL ORDER BY sent_at,id"""
        ):
            initial=dict(initial)
            meta=_metadata(initial)
            if meta.get("workflow") not in ACT.FIRST_TOUCH_WORKFLOW_VERSIONS:
                continue
            customer_id=initial["customer_id"]
            import lanjing_manual_info_followup as INFO_HANDOFF
            if INFO_HANDOFF.paused_recipient(
                    conn,customer_id,initial.get("to_addr")):
                # The human paused THIS generic mailbox. Never recreate
                # D7/D15/D30 stages for it; new named contacts get a separate
                # first-touch/new thread and their own subsequent cadence.
                continue
            if _stopped(conn,customer_id):
                tasks=conn.execute(
                    "SELECT id FROM tasks WHERE customer_id=? AND task_type=? AND status='open'",
                    (customer_id,TYPE)
                ).fetchall()
                for task in tasks:
                    conn.execute(
                        "UPDATE tasks SET status='cancelled',processing_state='reply_or_suppression',"
                        "updated_at=?,note=note||? WHERE id=?",
                        (now_str(),"\n客户已回复、退信或禁联；停止后续自动触达计划。",task["id"])
                    )
                    halted.append(task["id"])
                continue
            # Keep one authoritative no-reply owner. An already-approved generic
            # commitment must not be overridden by this second engine.
            if CADENCE_OWNER.decision(conn, customer_id).get("owner") != "lanjing":
                continue
            sends=_confirmed_email_sends(conn,customer_id)
            if not sends or sends[0]['id']!=initial['id']:
                continue
            # If a human-approved/scheduled/content-edited obsolete stage was
            # protected, do not open the next stage alongside it.
            if any(
                p['task_id'] in {
                    t['id'] for t in conn.execute(
                        """SELECT id FROM tasks WHERE customer_id=?
                           AND task_type=? AND status='open' AND note LIKE ?""",
                        (customer_id,TYPE,"%[first_touch="+initial['id']+";%")
                    ).fetchall()
                } for p in cross_engine['protected']
            ):
                continue
            import customer_cadence_service as CCS
            policy_row=conn.execute(
                "SELECT * FROM customers WHERE id=?",
                (customer_id,)).fetchone()
            cadence_policy=CCS.CV3.policy_for(conn,dict(policy_row) if policy_row else {"id":customer_id})
            policy_stamp=CCS.CV3.stamp(cadence_policy) if cadence_policy.get("stamped") else ""
            for step,offset in enumerate(cadence_policy["offsets"][:3],start=2):
                suffix=f"[first_touch={initial['id']};step={step}]"
                already=conn.execute(
                    "SELECT 1 FROM tasks WHERE customer_id=? AND task_type=? AND note LIKE ? LIMIT 1",
                    (customer_id,TYPE,"%"+suffix+"%")
                ).fetchone()
                if already:continue
                # The previous stage can be sent by either legitimate CRM
                # engine. Do not repeat it just because its task type differs.
                if step>2:
                    if len(sends)<step-1:
                        break
                    progressed=sends[step-2]
                import customer_cadence_service as CCS
                customer_row=conn.execute("SELECT country,tz FROM customers WHERE id=?",(customer_id,)).fetchone()
                customer=dict(customer_row) if customer_row else {}
                due_dt=CCS._bj_workday_target(customer,initial["sent_at"],offset)
                if step>2:
                    # Minimum stage-specific customer business days since the previous real send.
                    due_dt=max(due_dt,CCS._bj_workday_target(customer,progressed["sent_at"],cadence_policy["gaps"][step-2]))
                due=due_dt.strftime("%Y-%m-%d %H:%M:%S")
                tid=IdGen(conn,"tasks","TSK").next()
                step_names={2:"第二封",3:"第三封",4:"第四封"}
                conn.execute(
                    """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                       status,is_send,task_type,processing_state,requires_approval,
                       note,created_at,updated_at)
                       VALUES(?,?,?,?,
                              'follow_up','A','open',0,?,'awaiting_sent_followup_review',
                              1,?,?,?)""",
                    (tid,customer_id,"核查回复退信并审批澜晶"+step_names[step]+"跟进邮件",due,TYPE,
                     ("原澜晶首封已真实发送，后续按节奏 v3（客户等级 "+cadence_policy["tier"]
                      +"，市场 "+str(cadence_policy.get("market"))+"）第"
                      +"、".join(str(x) for x in cadence_policy["offsets"][:3])+"天分段执行。"
                      if policy_stamp else
                      "原澜晶首封已真实发送，后续按第7、15、30天分段执行。")
                     +"到期先核对客户回复和退信，起草后必须人工审批，禁止自动发信。"
                     +policy_stamp+suffix,now_str(),now_str())
                )
                started.append({"task_id":tid,"customer_id":customer_id,
                                "stage":step,"due":due})
        conn.commit()
        return {"ok":True,"created":started,"stopped":halted,
                "broken_thread_recovery":broken_thread_recovery,
                "scheduled":False,"sent":False,"policy":VERSION}
    finally:
        if own:conn.close()


_FIRST_TOUCH_OPENING = re.compile(
    r"\b(?:i\s*(?:am|'m)\s+(?:Alex|Iris)\s+(?:Li\s+)?from\b"
    r"|this\s+is\s+(?:Alex|Iris)\s+(?:Li\s+)?from\b"
    r"|Qingdao\s+Lanjing\s+Chemical\s+is\s+a\s+"
    r"(?:China[-\s]based|trading|polymer))",re.I
)
_CONTINUATION_CUE = re.compile(
    r"\b(?:follow(?:ing)?[-\s]?up|checking\s+(?:back|in)"
    r"|circling\s+back|reaching\s+out\s+again"
    r"|(?:my|our|the)\s+(?:earlier|previous|last)\s+(?:email|message)"
    r"|(?:earlier|previous|last)\s+(?:email|message)"
    r"|email\s+I\s+sent|message\s+I\s+sent"
    r"|as\s+(?:mentioned|discussed)\s+in\s+my\s+(?:email|message)"
    r"|in\s+my\s+(?:email|message)\s+(?:of|on))\b",re.I
)


def same_contact_followup_copy_errors(body:str)->list[str]:
    """An existing recipient must receive a genuine reminder, not a new intro.

    Do not require a new product or new buyer evidence; a light D7/D15 nudge
    is valid. RFC parent verification is the thread gate; an exact English
    continuation phrase is editorial advice, not a reason to spend another
    Provider call or reject an otherwise grounded follow-up.
    This applies only to no-reply same-contact cadence, never new recipients,
    inbound replies, quotes or other legitimate introductions.
    """
    # RFC thread and CRM history are the actual correctness checks. This
    # lexical clue must not veto a valid D7/D15/D30 supplier reminder.
    return []


def same_contact_followup_copy_advisories(body:str)->list[str]:
    authored=ERB.editable_reply_text(str(body or ""))
    return ([] if _CONTINUATION_CUE.search(authored)
            else ["consider_natural_previous_message_reference"])


def _unsupported_supplier_focus(focus, catalog)->list[str]:
    """Only reject explicit unauthorized SKU codes; allow product family names."""
    import ai_product_master_service as MASTER
    live=MASTER.catalogue_index(catalog)
    sku_code_re=re.compile(r"^(?:AO|UV|HALS|FR)[- ]?\d+[A-Z0-9-]*$",re.I)
    unsupported=[]
    for item in (focus or []):
        raw=str(item.get("code") if isinstance(item,dict) else item).strip()
        if not raw or not sku_code_re.match(raw):
            continue
        if MASTER.key(raw) not in live:
            unsupported.append(raw)
    return unsupported


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("retained_followup_copy")
def _generate_ai_followup(conn, customer, contact, previous, task, history, *, recipient_changed=False, rejection_info=None):
    """AI is mandatory. Only validated words can enter a reviewable email.

    Context is the real last SMTP-confirmed email, actual stage, current CRM
    timeline, and admissible product evidence. No static fallback.
    """
    import email_ai_provider as AIP
    provider=AIP.provider_status()
    if AIP.quota_wait_state("generate_customer_followup_v1"):
        if rejection_info is not None:rejection_info["reasons"]=["provider_quota_wait"]
        return None
    if not provider.get("callable") or provider.get("mode")=="fake":
        return None
    # Bind the actual sender before asking the Provider to write any copy.
    # A 4192 Alex SENT mail can be the direct RFC parent for the same real
    # Alex mailbox in 4193, despite the missing internal mailbox_account_id.
    import multi_sales_email_policy as PERSON_POLICY
    import multi_sales_mailbox as PERSON_MAIL
    try:
        sender=PERSON_POLICY.ai_sender_context(conn,customer["id"])
    except PERSON_MAIL.MailboxIdentityError:
        if rejection_info is not None:
            rejection_info["reasons"]=["employee_sender_identity_not_ready"]
        return None
    if sender:
        prior_owner=previous.get("sales_owner_user_id")
        prior_mailbox=previous.get("mailbox_account_id")
        # 4192 receipts have no personal sender fields. Only Alex may reuse
        # an unbound historic receipt, after strict SMTP/RFC verification below.
        legacy_alex=(prior_mailbox is None and sender["user_id"]=="usr_alex"
                     and prior_owner in (None,"usr_alex"))
        current_sender=(prior_owner==sender["user_id"]
                        and prior_mailbox==sender["mailbox_account_id"])
        if not (legacy_alex or current_sender):
            if rejection_info is not None:
                rejection_info["reasons"]=["previous_sender_not_verified_for_employee"]
            return None
        from multi_sales_sent_parent_proof import verified_legacy_alex_source
        if legacy_alex and not verified_legacy_alex_source(
                conn,previous,customer_id=customer["id"],
                contact_id=str(previous.get("contact_id") or ""),
                to_addr=str(previous.get("to_addr") or ""),
                owner_user_id=sender["user_id"],
                mailbox_account_id=sender["mailbox_account_id"]):
            if rejection_info is not None:
                rejection_info["reasons"]=["legacy_alex_parent_smtp_unverified"]
            return None
        if rejection_info is not None:
            rejection_info["sender_binding"]={k:sender[k] for k in
                ("user_id","mailbox_account_id","signature_hash")}
            rejection_info["personal_sender"]=sender
            rejection_info["verified_legacy_alex_thread"]=legacy_alex
    # A customer may have contacted both a general inbox and a named buyer.
    # The company-wide D15 stage is NOT the third email to a named contact.
    # Give the Provider the recipient-specific real-send count.
    recipient_prior_sends=conn.execute(
        """SELECT COUNT(DISTINCT smtp_message_id) FROM email_outbox
           WHERE customer_id=? AND LOWER(TRIM(to_addr))=LOWER(TRIM(?))
             AND status IN ('sent','sent_archive_failed')
             AND sent_at IS NOT NULL
             AND TRIM(COALESCE(smtp_message_id,''))<>''""",
        (customer["id"],contact.get("email") or ""),
    ).fetchone()[0]
    if rejection_info is not None:
        rejection_info["recipient_prior_sends"]=recipient_prior_sends
    catalog,matched=FIRST._products(conn,history)
    allowed=[{"code":str(p["code"])} for p in matched if p.get("code")][:6]
    import lanjing_historical_referral_intelligence as REFERRAL
    history_pack=REFERRAL.provider_history_pack(history,company_domain=customer.get("domain") or "")
    company_identity=dict(LBC.COMPANY)
    business_context=LBC.provider_context(conn,technical=False)
    if sender:
        company_identity.update(
            sender_name=sender["sender_display_name"],
            sender_email=sender["sender_email"],
            sender_tel="",sender_whatsapp="")
        business_context={**business_context,"company":{
            **(business_context.get("company") or {}),**company_identity}}
    from contact_identity_policy import load_customer_contacts, recipient_context
    followup_customer_contacts=load_customer_contacts(conn,customer.get("id"))
    followup_identity=recipient_context(
        contact,customer_contacts=followup_customer_contacts,
        company_name=customer.get("name"))
    context={
        "company_id":"LANJING","company_identity":company_identity,
        "luoke_business_context":business_context,
        "sender_identity":({"name":sender["sender_display_name"],
                            "email":sender["sender_email"]} if sender else {}),
        # Routing upgrade is NOT a new email relationship.
        "fresh_thread_after_legacy":False,
        "verified_legacy_alex_thread":bool(sender and
                            not previous.get("mailbox_account_id")),
        "business_relation_state":"followup_after_confirmed_sent",
        "customer":{"id":customer["id"],"company_name":customer["name"],
                    "country":customer.get("country"),
                    "customer_type":customer.get("customer_type")},
        "contact":{"name":contact.get("name"),"role_class":contact.get("role_class"),
                   "role":contact.get("role"),"email":contact.get("email"),
                   "identity_and_greeting":followup_identity},
        "task":{"id":task["id"],"task_type":TYPE,"action":task.get("action"),
                "note":task.get("note"),"due_date":task.get("due_date")},
        "latest_outbound":{"subject":previous.get("subject"),
                           "body":LBC.strip_email_signature(
                               previous.get("body_text") or ""),
                           "sent_at":previous.get("sent_at"),
                           "message_id":previous.get("smtp_message_id"),
                           "recipient":previous.get("to_addr")},
        "recipient_changed":recipient_changed,
        "recipient_prior_confirmed_sends":recipient_prior_sends,
        "recipient_touch_number":recipient_prior_sends+1,
        "full_historical_relationship":history_pack,
        "allowed_products":allowed,"focus_products":[],
        "evidence":REFERRAL.provider_incremental_evidence(history,history_pack,limit=18),
        "constraints":[
            "Draft stage-specific email based on last SMTP-confirmed send and CRM timeline.",
            "The recipient was selected using independently verified named contacts"
            " and archived actual inbound correspondence when available.",
            "Never ask a public/R&D inbox to refer a buyer when the historical"
            " account has already named business correspondents who replied.",
            "When switching to a newly verified actual correspondent, write a"
            " new standalone message, never imply they saw another mailbox's thread.",
            "No invented order, quotations, samples, grades, technical claims or prices.",
            "For a new recipient, do not imply they read any old thread.",
            "No salutation/signature manipulation; CRM appends the approved signature.",
            "For a SAME-RECIPIENT follow-up, the buyer has already received a real email. "
            "This is NOT a first-contact introduction. Explicitly refer naturally to "
            "the earlier sent message, never introduce Alex or Qingdao Lanjing again "
            "as if first contacting them, and avoid restating the full original pitch. "
            "A short considerate reminder is enough; do not invent customer replies. "
            "Use recipient_prior_confirmed_sends to distinguish a company's third "
            "email from a named contact's FIRST follow-up.",
            "Draft only; human approval is mandatory before sending.",
        ],
    }
    if sender:
        context["constraints"].extend([
            "The verified sender is "+sender["sender_display_name"]+
            " ("+sender["sender_email"]+"); do not use any other employee's identity.",
            "Do not append a signature. CRM uses this employee's saved signature.",
        ])
        if not previous.get("mailbox_account_id"):
            context["constraints"].append(
                "The prior SENT email was sent by the SAME Alex mailbox under "
                "4192. Continue the exact original conversation, keeping its "
                "original subject with Re: and its verified Message-ID and "
                "quoted original. Do not treat a CRM channel upgrade as a new "
                "outreach or rewrite a historical subject. Only a real change "
                "of recipient starts a new conversation.")
    try:
        import ai_writing_correspondence_adapter as THREE_LAYER_REPLY
        payload=THREE_LAYER_REPLY.generate(
            conn,customer["id"],contact.get("id"),context,
            lane="followup",legacy_provider=AIP.generate_followup,
            thread_subject=(str(previous.get("subject") or "")
                            if not recipient_changed else None))
        subject=str(payload.get("suggested_subject") or "").strip()
        body=str(payload.get("suggested_body") or "").strip()
        confidence=float(payload.get("confidence") or 0)
        focus=payload.get("focus_products") or []
        violations=[]
        import lanjing_unified_mail_gate as MAIL_GATE
        if rejection_info is not None:
            rejection_info["unified_semantic_advisories"]=MAIL_GATE.serialize(
                MAIL_GATE.writing_advisories(stage="followup",subject=subject,
                    body=body,risk_flags=payload.get("risk_flags") or [],
                    confidence=confidence))
        if not subject or len(subject)>998:violations.append("invalid_subject_transport")
        if not body or len(body)>20000:violations.append("invalid_body_transport")
        if _unsupported_supplier_focus(focus,catalog):
            violations.append("unsupported_product")
        repeated_referral=REFERRAL.redundant_contact_request(
            history,company_domain=customer.get("domain") or "",
            recipient=contact.get("email") or "",draft_body=body)
        if repeated_referral["blocked"] and rejection_info is not None:
            rejection_info.setdefault("semantic_advisories",[]).append(
                "possible_redundant_procurement_referral")
        if violations:
            if rejection_info is not None:rejection_info["reasons"]=violations
            return None
        if recipient_changed:
            # A new contact is a new thread and must pass first-touch copy
            # gates; never imply they received the previous email.
            subject=re.sub(r"^\s*re\s*:\s*","",subject,flags=re.I)
            import first_touch_subject_policy as SUPPLIER_SUBJECT
            subject,_=SUPPLIER_SUBJECT.supplier_subject(
                subject,evidence=context.get("evidence"))
            if FIRST.copy_errors(subject,body):
                if rejection_info is not None:
                    rejection_info["reasons"]=["new_recipient_copy_policy"]
                return None
        else:
            # The original first-touch validator deliberately prohibits
            # prior-contact claims. Real stage-specific follow-ups MUST
            # instead use the mature AI follow-up evidence validator.
            import email_followup_service as FUP
            checked=FUP._normalize(payload,context)
            if checked.get("risk_flags") and rejection_info is not None:
                rejection_info.setdefault("semantic_advisories",[]).extend(
                    str(x)[:160] for x in checked["risk_flags"][:6])
            subject=checked["subject"]
            body=checked["body"]
        if not recipient_changed:
            continuity_errors=same_contact_followup_copy_errors(body)
            if continuity_errors:
                if rejection_info is not None:
                    rejection_info["reasons"]=continuity_errors
                return None
            if rejection_info is not None:
                rejection_info["soft_advisories"]=same_contact_followup_copy_advisories(body)
        if sender and sender["user_id"]!="usr_alex" and "Alex Li" in body:
            if rejection_info is not None:
                rejection_info["reasons"]=["incorrect_employee_in_followup_copy"]
            return None
        sig=(sender["signature"]["signature_text"] if sender else None)
        return subject,LBC.ensure_email_signature(body,sig)
    except AIP.ProviderQuotaError:
        if rejection_info is not None:rejection_info['reasons']=['provider_quota_wait']
        return None
    except Exception as exc:
        if rejection_info is not None:
            rejection_info["provider_error_kind"]=type(exc).__name__
            rejection_info["provider_error_stage"]=_writer_failure_stage(exc)
        return None


def reconcile_missing_cadence_quotes(conn, *, limit=24):
    """Repair only unapproved Lanjing cadence replies with VERIFIED RFC parent.

    Preserve signed HTML, author text, sender, recipient, attachments and
    scheduled suggestion. Never repair a changed recipient or an already
    approved/scheduled/sent email. Never approve or dispatch on behalf of staff.
    """
    repaired=[]
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.task_type=?
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.approved_at IS NULL AND e.review_held_at IS NULL
             AND TRIM(COALESCE(e.in_reply_to,''))<>''
           ORDER BY e.created_at,e.id LIMIT ?""",
        (TYPE,max(1,min(int(limit),200))),
    ).fetchall()
    for raw in rows:
        mail=dict(raw)
        if not mail.get("content_hash") or EOS.compute_content_hash(mail)!=mail["content_hash"]:
            continue
        task=conn.execute("SELECT * FROM tasks WHERE id=?",(mail["task_id"],)).fetchone()
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (mail["contact_id"],mail["customer_id"]),
        ).fetchone() if mail.get("contact_id") else None
        if not task or not contact:
            continue
        if str(contact["email"] or "").strip().casefold()!=str(mail["to_addr"] or "").strip().casefold():
            continue
        parent=THREAD._linked_outbound_thread_parent(conn,dict(task),dict(contact))
        if not parent:
            continue
        expected_id,expected_refs=ERB.reply_thread_fields(parent)
        if expected_id!=str(mail["in_reply_to"] or "").strip():
            continue
        try:current_refs=json.loads(mail.get("references_json") or "[]")
        except (TypeError,ValueError):continue
        if not isinstance(current_refs,list) or not set(expected_refs).issubset(set(current_refs)):
            continue
        if ERB.has_matching_parent_quote(mail["body_text"],mail["body_html"],parent):
            continue
        if not ERB.editable_reply_text(mail["body_text"]).strip():
            continue
        new_text,new_html=ERB.append_parent_quote_preserving_existing(
            mail["body_text"],mail["body_html"],parent)
        if not ERB.has_matching_parent_quote(new_text,new_html,parent):
            continue
        modified={**mail,"body_text":new_text,"body_html":new_html}
        stamp=now_str()
        digest=EOS.compute_content_hash(modified)
        updated=conn.execute(
            """UPDATE email_outbox SET body_text=?,body_html=?,content_hash=?,
                      updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND review_held_at IS NULL
                 AND content_hash=? AND in_reply_to=?""",
            (new_text,new_html,digest,stamp,mail["id"],mail["content_hash"],expected_id),
        ).rowcount
        if updated:
            SV.log_change(
                conn,"email_outbox",mail["id"],"thread_quote",
                "missing","restored",
                reason=("系统自检：澜晶无回复跟进已绑定真实已发同收件人父邮件；"
                        "仅附加可见的原邮件引用，保留原草稿、签名、时间、审批状态；未发送"),
                actor="lanjing_cadence_thread_reconciler",
            )
            repaired.append(mail["id"])
    return {"ok":True,"repaired":len(repaired),"items":repaired,
            "sent":False,"approved":False}


def prepare_due_approval(conn=None, *, limit=2, today=None):
    """At the follow-up date, prepare a reply-thread *approval*, never send."""
    own=conn is None
    conn=conn or get_conn()
    today=today or dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    prepared=[]
    blocked={}
    provider_attempts=0
    retry_deferred=0
    scanned=0
    budget=max(0,min(int(limit),MAX_DRAFTS_PER_CYCLE))
    try:
        FIRST._scope(conn)
        if budget==0:
            return {"ok":True,"prepared":[],"scanned":0,"provider_attempts":0,
                    "retry_deferred":0,"blocked":{},"sent":False,"approved":False}
        # No candidate LIMIT: an ineligible first/second customer must not
        # starve every later, eligible retained account in each worker cycle.
        import daily_outreach_planner as PLANNER
        due_rows=[dict(x) for x in conn.execute(
            """SELECT * FROM tasks WHERE task_type=? AND status='open'
               AND processing_state='awaiting_sent_followup_review'
               AND due_date<=?
               AND (next_worker_at IS NULL OR next_worker_at<=?)
               ORDER BY due_date,id""",
            (TYPE,today,today)
        ).fetchall()]
        import release_drain as DRAIN
        for r in PLANNER.reorder(conn,due_rows):
            if DRAIN.bg_holding("crm"):
                break
            if len(prepared)>=budget:
                break
            scanned+=1
            task=dict(r)
            cid=task["customer_id"]
            stage_errors=stage_validation_errors(
                conn,{"task_id":task["id"],"send_at_beijing":task["due_date"]})
            if stage_errors:
                blocked["stage_mismatch_or_premature"]=blocked.get(
                    "stage_mismatch_or_premature",0)+1
                continue
            if CADENCE_OWNER.decision(conn,cid).get("owner") != "lanjing":
                # The source owner may change after reply, an active commercial
                # opportunity or an already-approved task on another engine.
                blocked["cadence_owner_changed"]=blocked.get("cadence_owner_changed",0)+1
                continue

            if _stopped(conn,cid):
                conn.execute("UPDATE tasks SET status='cancelled',processing_state='reply_or_suppression',updated_at=? WHERE id=?",
                             (now_str(),task["id"]))
                conn.commit()
                continue
            if FIRST._active_draft(conn,cid):
                blocked["active_draft"]=blocked.get("active_draft",0)+1
                continue
            sent=conn.execute(
                """SELECT * FROM email_outbox WHERE customer_id=? AND status='sent'
                   AND smtp_message_id IS NOT NULL ORDER BY sent_at DESC LIMIT 1""",
                (cid,)
            ).fetchone()
            if not sent:
                blocked["no_confirmed_sent"]=blocked.get("no_confirmed_sent",0)+1
                continue
            previous=dict(sent)
            contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                                 (previous["contact_id"],cid)).fetchone()
            contact=dict(contact) if contact else {}
            # Real named inbound correspondents from the linked former
            # customer history outrank the old generic/R&D mailbox once the
            # individual email has independently passed Lanjing's CRM gates.
            # A switch is ONE new thread, never a reply to another mailbox.
            import lanjing_historical_referral_intelligence as REFERRAL
            profile,full_history=FIRST._facts(conn,cid)
            preferred=REFERRAL.preferred_replied_contact(
                conn,profile,full_history,previous_contact=contact)
            new_recipient=bool(preferred.get("changed"))
            if new_recipient:
                contact=preferred["contact"]
            from lanjing_historical_contact_sync_service import SOURCE_PREFIX
            if not new_recipient and preferred.get("reason")==(
                    "no_actual_inbound_historical_correspondent"):
                newer=conn.execute(
                    "SELECT * FROM contacts WHERE customer_id=? AND is_primary=1 "
                    "AND source LIKE ? AND verify_result='通过' AND email_mx=1 "
                    "AND verified_at IS NOT NULL AND is_do_not_send=0 LIMIT 1",
                    (cid,SOURCE_PREFIX+"%")).fetchone()
                new_recipient=bool(newer and newer["id"]!=contact.get("id"))
                if new_recipient:contact=dict(newer)
            if FIRST._contact_errors(contact):
                blocked["contact_not_verified"]=blocked.get("contact_not_verified",0)+1
                continue
            company,history=FIRST._facts(conn,cid,contact["email"])
            if FIRST._restriction_errors(company,history,contact["email"]):
                blocked["customer_restriction"]=blocked.get("customer_restriction",0)+1
                continue
            if (new_recipient and REFERRAL.relationship_first_touch_block(
                    conn,company,history,contact["email"])):
                blocked["known_buyer_path"]=blocked.get("known_buyer_path",0)+1
                continue
            import customer_timezone_inference as TZ_INFER
            timestamp=TZ_INFER.send_plan_for_customer(
                conn,
                company,
                to_addr=contact.get("email"),
                owner_user_id=company.get("owner_user_id"),
                allow_fallback=True,
            )
            if not timestamp.get("email_bj"):
                blocked["no_customer_workday"]=blocked.get("no_customer_workday",0)+1
                continue
            if int(task.get("attempt_index") or 0)>=MAX_FAILED_DRAFT_ATTEMPTS:
                # Old tasks can have double-digit attempts from the previous
                # unlimited loop. Only a specifically retired false rejection
                # gets one durably recorded natural-schedule recovery attempt.
                if not _authorize_one_policy_repair_retry(conn,task):
                    _halt_exhausted_ai(
                        conn,task,reason_code=_latest_followup_failure(
                            conn,task["id"]))
                    blocked["retry_exhausted_needs_human"]=(
                        blocked.get("retry_exhausted_needs_human",0)+1)
                    continue
            import approval_budget_service as APPROVAL
            import ai_mail_validation_log as VALIDATION
            import multi_sales_email_policy as SENDER
            if not APPROVAL.check(conn,"email",customer_id=cid)["allowed"]:
                VALIDATION.record(conn,lane="retained_followup",stage="pre_provider",reasons=["approval_cap_reached"],task_id=task["id"],customer_id=cid,contact_id=contact["id"],calls=[])
                blocked["approval_cap_reached"]=blocked.get("approval_cap_reached",0)+1
                continue
            try:pre_sender=SENDER.ai_sender_context(conn,cid)
            except Exception:
                VALIDATION.record(conn,lane="retained_followup",stage="pre_provider",reasons=["employee_sender_identity_not_ready"],task_id=task["id"],customer_id=cid,contact_id=contact["id"],calls=[])
                blocked["employee_sender_identity_not_ready"]=blocked.get("employee_sender_identity_not_ready",0)+1
                continue
            if not new_recipient:
                pre_parent=THREAD._linked_outbound_thread_parent(conn,task,contact,personal_sender=pre_sender)
                pre_mid,pre_refs=ERB.reply_thread_fields(pre_parent) if pre_parent else ("",[])
                if not pre_parent or pre_mid!=str(previous["smtp_message_id"]).strip():
                    VALIDATION.record(conn,lane="retained_followup",stage="pre_provider",reasons=["unverifiable_parent_thread"],task_id=task["id"],customer_id=cid,contact_id=contact["id"],calls=[])
                    blocked["unverifiable_parent_thread"]=blocked.get("unverifiable_parent_thread",0)+1
                    _defer_failed_ai(conn,task,reason_code="unverifiable_parent_thread")
                    continue
            # Provider inference must never hold a database write lock.
            if conn.in_transaction:conn.commit()
            provider_attempts+=1
            rejection_info={}
            authored=_generate_ai_followup(
                conn,company,contact,previous,task,history,
                recipient_changed=new_recipient,rejection_info=rejection_info)
            if not authored:
                if 'provider_quota_wait' in rejection_info.get('reasons',[]):
                    provider_attempts-=1;blocked['provider_quota_wait']=1;break
                if "already_replied_contact_reasked" in rejection_info.get("reasons",[]):
                    import lanjing_historical_referral_intelligence as REFERRAL
                    REFERRAL.stage_reply_correspondents(conn,company,history,limit=6)
                    conn.execute(
                        """UPDATE tasks SET processing_state='needs_human',
                           action='核实历史真实回复的联系人及旧限制后重新开发',
                           updated_at=?,note=note||?
                           WHERE id=? AND status='open'
                             AND processing_state='awaiting_sent_followup_review'""",
                        (now_str(),"\n历史客户已有明确回复的负责人，AI 仍重复向研发邮箱请求转介；"
                         "本任务暂停，需先核实旧联系路径并生成独立待审批邮件。",
                         task["id"]),
                    )
                    conn.commit()
                    blocked["known_replied_contact_route"]=(
                        blocked.get("known_replied_contact_route",0)+1)
                    continue
                # Distinguish pre-Provider identity/policy rejection from a
                # model outage; the worker must not log only "retry" forever.
                reasons=[str(x) for x in (rejection_info.get("reasons") or [])]
                if not reasons:
                    kind=str(rejection_info.get("provider_error_kind") or "")
                    stage=str(rejection_info.get("provider_error_stage") or "")
                    reasons=[("writer_"+stage+"_"+kind) if kind and stage else
                             "writer_exception_"+kind if kind else
                             "writer_returned_no_draft"]
                for reason in reasons[:4]:
                    key="ai_rejection_"+(
                        re.sub(r"[^a-zA-Z0-9_]", "_",reason)[:80] or "unspecified")
                    blocked[key]=blocked.get(key,0)+1
                _defer_failed_ai(conn,task,reason_code=reasons[0])
                retry_deferred+=1
                continue
            subject,body=authored
            personal_sender=rejection_info.get("personal_sender")
            expected_binding=rejection_info.get("sender_binding")
            verified_legacy_alex_thread=bool(
                rejection_info.get("verified_legacy_alex_thread"))
            if not new_recipient:
                subject=str(previous.get("subject") or subject).strip()
                if not subject.lower().startswith("re:"):
                    subject="Re: "+subject
            message_id=str(previous["smtp_message_id"]).strip()
            refs=[message_id] if message_id else []
            subject_before_review=None
            if new_recipient:
                # Only a CHANGE OF RECIPIENT starts a new email conversation.
                # A 4192→4193 routing migration never changes Alex's thread.
                import first_touch_subject_policy as SUBJECT_POLICY
                original_new_subject=subject
                subject=re.sub(r"^\s*re\s*:\s*","",subject,flags=re.I)
                subject,rewritten=SUBJECT_POLICY.supplier_subject(subject)
                if rewritten:
                    subject_before_review=original_new_subject[:180]
                if not subject or SUBJECT_POLICY.needs_supplier_rewrite(subject):
                    _defer_failed_ai(conn,task)
                    retry_deferred+=1
                    blocked["invalid_new_thread_supplier_subject"]=(
                        blocked.get("invalid_new_thread_supplier_subject",0)+1)
                    continue
                message_id=""
                refs=[]
            parent=None
            if not new_recipient:
                # A true same-address follow-up must keep both RFC headers
                # AND the visible directly quoted original, even in the
                # approval preview. The existing Lanjing signature stays
                # untouched; do not regenerate it with Luoke defaults.
                parent=THREAD._linked_outbound_thread_parent(
                    conn,task,contact,personal_sender=personal_sender)
                if not parent or str(parent.get("message_id") or "").strip()!=message_id:
                    blocked["unverifiable_parent_thread"]=blocked.get(
                        "unverifiable_parent_thread",0)+1
                    continue
                expected_mid,refs=ERB.reply_thread_fields(parent)
                if expected_mid!=message_id:
                    blocked["unverifiable_parent_thread"]=blocked.get(
                        "unverifiable_parent_thread",0)+1
                    continue
            import email_ai_provider as AIP
            source=AIP.provider_status()
            if source.get("mode") not in ("codex","http","antigravity"):
                _defer_failed_ai(conn,task)
                retry_deferred+=1
                continue
            sig=(personal_sender or {}).get("signature") or {}
            message={
                "to_addr":contact["email"],"cc":"","subject":subject,"body_text":body,
                "body_html":LBC.ensure_email_html_signature(
                    body,sig.get("signature_text"),sig.get("signature_html")),
                "attachments_json":"[]",
                "send_at_beijing":timestamp["email_bj"],
                "in_reply_to":message_id,"references_json":json.dumps(refs),
            }
            if parent:
                message["body_text"],message["body_html"]=(
                    ERB.append_parent_quote_preserving_existing(
                        message["body_text"],message["body_html"],parent))
                if not ERB.has_matching_parent_quote(
                    message["body_text"],message["body_html"],parent):
                    blocked["unverifiable_parent_quote"]=blocked.get(
                        "unverifiable_parent_quote",0)+1
                    continue
            message["content_hash"]=EOS.compute_content_hash(message)
            # Revalidate after slow Provider inference. Inbound replies, new
            # outboxes, contact suppression or an additional real send can
            # arrive during that call; they invalidate the candidate draft.
            conn.execute("BEGIN IMMEDIATE")
            current_task=conn.execute(
                "SELECT status,processing_state,due_date FROM tasks WHERE id=?",
                (task["id"],),
            ).fetchone()
            latest_sent=conn.execute(
                """SELECT id,smtp_message_id FROM email_outbox WHERE customer_id=?
                   AND status='sent' AND smtp_message_id IS NOT NULL
                   ORDER BY sent_at DESC LIMIT 1""",(cid,),
            ).fetchone()
            current_contact=conn.execute(
                "SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (contact["id"],cid),
            ).fetchone()
            if (not current_task or current_task["status"]!="open"
                    or current_task["processing_state"]!="awaiting_sent_followup_review"
                    or current_task["due_date"]!=task["due_date"]
                    or not latest_sent or latest_sent["id"]!=previous["id"]
                    or latest_sent["smtp_message_id"]!=previous["smtp_message_id"]
                    or not current_contact or FIRST._contact_errors(dict(current_contact))
                    or FIRST._active_draft(conn,cid)
                    or CADENCE_OWNER.decision(conn,cid).get("owner")!="lanjing"
                    or _stopped(conn,cid)):
                conn.rollback()
                blocked["changed_during_ai"]=blocked.get("changed_during_ai",0)+1
                continue
            # The sender's identity/signature may have changed while the
            # remote model was working. Never rebind old AI copy to a new one.
            if expected_binding:
                import multi_sales_email_policy as PERSON_POLICY
                try:
                    current_sender=PERSON_POLICY.ai_sender_context(conn,cid)
                except Exception:
                    current_sender=None
                if (not current_sender or any(
                    current_sender[k]!=expected_binding.get(k) for k in
                    ("user_id","mailbox_account_id","signature_hash"))):
                    conn.rollback()
                    _defer_failed_ai(conn,task)
                    retry_deferred+=1
                    blocked["employee_sender_changed_during_ai"]=(
                        blocked.get("employee_sender_changed_during_ai",0)+1)
                    continue
            if not APPROVAL.check(conn,"email",customer_id=cid)["allowed"]:
                conn.rollback()
                VALIDATION.record(conn,lane="retained_followup",stage="draft_persist",reasons=["approval_cap_reached_during_ai"],customer_id=cid,task_id=task["id"],contact_id=contact["id"])
                blocked["approval_cap_reached"]=blocked.get("approval_cap_reached",0)+1
                continue
            final_slot = SV.finalize_outbox_schedule_slot(
                conn,
                country=company.get("country"),
                tz=company.get("tz"),
                send_at_beijing=message.get("send_at_beijing"),
                mailbox_account_id=(expected_binding or {}).get("mailbox_account_id"),
                owner_user_id=(expected_binding or {}).get("user_id") or company.get("owner_user_id"),
                is_reply=False,
                is_manual=False,
            )
            if final_slot.get("collision_retry_needed"):
                message = {**message, "send_at_beijing": None}
                message["content_hash"] = EOS.compute_content_hash(message)
            elif final_slot.get("send_at_beijing") != message.get("send_at_beijing"):
                message = {**message, "send_at_beijing": final_slot.get("send_at_beijing")}
                message["content_hash"] = EOS.compute_content_hash(message)
            eid=IdGen(conn,"email_outbox","EML").next()
            meta={"company_id":"LANJING","workflow":VERSION,"original_sent_id":previous["id"],
                  "sender_binding":expected_binding,
                  **(
                      {
                          "schedule_collision_retry_needed": True,
                          "schedule_collision_error": final_slot.get("collision_error"),
                          "local_send_reason": "collision_check_retry_needed",
                      }
                      if final_slot.get("collision_retry_needed")
                      else {}
                  ),
                  "fresh_thread_after_legacy":False,
                  "verified_legacy_alex_thread":verified_legacy_alex_thread,
                  "recipient_prior_sends":rejection_info.get("recipient_prior_sends"),
                  "recipient_touch_number":(
                      int(rejection_info.get("recipient_prior_sends") or 0)+1),
                  "subject_review":("supplier_side_new_thread_rewritten"
                                    if subject_before_review else None),
                  "subject_before_review":subject_before_review,
                   "is_followup":True,"human_approval_required":True,
                   "followup_soft_advisories":rejection_info.get("soft_advisories",[]),
                  "historical_referral_recipient_switch":new_recipient,
                   "ai_provider_required":True,"copy_origin":"ai_provider",
                   "followup_stage":task.get("action"),
                   "provider_mode":source["mode"]}
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,to_addr,cc,subject,
                   body_text,body_html,attachments_json,send_at_beijing,in_reply_to,references_json,
                   status,approval_status,content_hash,ai_provider,ai_metadata_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,
                          ?,?,?,?)""",
                (eid,cid,contact["id"],task["id"],message["to_addr"],message["cc"],message["subject"],
                 message["body_text"],message["body_html"],message["attachments_json"],
                 message["send_at_beijing"],message["in_reply_to"],message["references_json"],
                 message["content_hash"],source["mode"],json.dumps(meta,ensure_ascii=False),now_str(),now_str())
            )
            import multi_sales_email_policy as MULTI_EMAIL
            import multi_sales_mailbox as PERSONAL_MAIL
            try:
                MULTI_EMAIL.freeze_new_draft(conn,eid)
            except PERSONAL_MAIL.MailboxIdentityError:
                conn.rollback()
                _defer_failed_ai(conn,task)
                retry_deferred+=1
                blocked["employee_sender_draft_guard"]=(
                    blocked.get("employee_sender_draft_guard",0)+1)
                continue
            out=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone())
            blockers=(FIRST.approval_errors(conn,out)+
                      EOS.outbound_closing_errors(out,conn=conn))
            if (not out.get("mailbox_account_id") and
                    not EOS.signature_payload_consistent(out,conn=conn)):
                blockers.append("legacy_signature_mismatch")
            if blockers:
                conn.rollback()
                VALIDATION.record(conn,lane="retained_followup",stage="draft_persist",reasons=blockers,customer_id=cid,task_id=task["id"],contact_id=contact["id"])
                _defer_failed_ai(conn,task,reason_code=str(blockers[0])[:150])
                retry_deferred+=1
                blocked["approval_or_signature"]=blocked.get("approval_or_signature",0)+1
                continue
            conn.execute("UPDATE tasks SET kind='waiting',processing_state='awaiting_followup_approval',next_worker_at=NULL,updated_at=? WHERE id=?",
                         (now_str(),task["id"]))
            conn.commit()
            prepared.append({"task_id":task["id"],"outbox_id":eid})
        return {"ok":True,"prepared":prepared,"scanned":scanned,
                "provider_attempts":provider_attempts,
                "retry_deferred":retry_deferred,"blocked":blocked,
                "sent":False,"approved":False}
    finally:
        if own:conn.close()
