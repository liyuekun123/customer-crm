"""Private recovery transaction using original canonical rendering, synthetic copy only."""
import json
import os
from contextlib import nullcontext
from copy import deepcopy
from postgres_recovery_draft_claim import GRANTS as CLAIM_GRANTS, read_admission, _stable
from postgres_recovery_draft_preflight import RecoverySwapPort, inspect_port
from postgres_qev_gate import RecoverySwapEvidence
from postgres_worker_preflight import missing_prerequisites
from approval_repository import PostgresApprovalRepository
from postgres_recipient_purpose_worker import AUDIT_COLUMNS
from approval_draft_persistence import _insert_statement
import lanjing_qev_contact_recovery as R
import lanjing_recipient_purpose_recovery as P
import lanjing_initial_outreach_service as FIRST
import email_outbox_service as EOS
import multi_sales_email_policy as SENDER
import multi_sales_mailbox as MAIL
import services as AUDIT
import agent_work_service as AWS
import prospect_first_touch_qev as QDEP
import customer_lifecycle_service as CLS
from postgres_commercial_context import READS as CONTEXT_READS,ContextPort,prepare_copy_writer,prepare_copy_writer_isolated
import ai_writing_first_touch_adapter as ADAPTER
import ai_sales_draft_service as SALES
import postgres_recovery_final_review as FINAL

FIELDS=tuple("""id customer_id contact_id task_id to_addr cc subject body_text body_html
 attachments_json references_json send_at_beijing status approval_status content_hash created_at updated_at
 sales_owner_user_id mailbox_account_id sender_identity_hash signature_snapshot_hash ai_provider ai_model ai_prompt_version ai_context_hash ai_metadata_json""".split())
INSERT=_insert_statement("email_outbox",FIELDS)
GRANTS=deepcopy(CLAIM_GRANTS)
for table,cols in list(CONTEXT_READS.items())+list(FINAL.READS.items()):
    ops=GRANTS.setdefault(table,{})
    if "SELECT" not in ops:ops["SELECT"]=cols
    elif ops["SELECT"] is not None:ops["SELECT"]=",".join(dict.fromkeys((ops["SELECT"]+","+cols).split(",")))
GRANTS["recovery_draft_claims"].pop("INSERT")
GRANTS["recovery_draft_claims"]["DELETE"]=None
GRANTS["ordinary_first_touch_claims"]["DELETE"]=None
GRANTS["email_outbox"]["SELECT"]+=",ai_provider"
GRANTS["email_outbox"]["UPDATE"]="status,approval_status,approved_content_hash,approved_at,approved_by,updated_at"
GRANTS["email_outbox"]["INSERT"]=",".join(FIELDS)
GRANTS["tasks"]["UPDATE"]="processing_state,kind,is_send,requires_approval,next_worker_at,updated_at,note"
GRANTS["tasks"]["INSERT"]="id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,note,created_at,updated_at"
from postgres_initial_human_gate import TASK_FIELDS,GATE_FIELDS,GATE_INSERT,GATE_UPDATE
GRANTS["tasks"]["INSERT"]=",".join(dict.fromkeys((GRANTS["tasks"]["INSERT"]+","+TASK_FIELDS).split(",")))
GRANTS["tasks"]["UPDATE"]+=",action"
GRANTS["task_gates"]={"SELECT":GATE_FIELDS,"INSERT":GATE_INSERT+",status","UPDATE":GATE_UPDATE}
GRANTS["crm_intake_trial_jobs"]["UPDATE"]="contact_id,outbox_id,last_error,updated_at"
GRANTS["crm_contact_recovery_jobs"]["UPDATE"]="state,last_reason,next_worker_at,updated_at,selected_contact_id,new_email_id,draft_attempts,last_draft_date"
GRANTS["crm_contact_recovery_events"]={"INSERT":"recovery_id,happened_at,old_state,new_state,reason,selected_contact_id,new_email_id,actor"}
GRANTS["change_log"]["INSERT"]=",".join(AUDIT_COLUMNS)
from postgres_qev_recovery import GRANTS as RECOVERY_GRANTS
GRANTS["crm_notifications"]=deepcopy(RECOVERY_GRANTS["crm_notifications"])

from postgres_recovery_provider import YIELD_FIELDS,YIELD_TASK
GRANTS["provider_copy_yield"]={"SELECT":YIELD_FIELDS,"INSERT":YIELD_FIELDS,
    "UPDATE":",".join(YIELD_FIELDS.split(",")[2:])}

def swap_fixture(reader,writer,job_id,*,token,new_id=None,transport,key,new_task_id=None,writer_result=None,knowledge=None,provider_fixture=None):
    from postgres_writer_source_versions import SourceBundle
    bundle=SourceBundle(knowledge) if writer_result is not None or provider_fixture is not None else None
    with bundle.pin() if bundle else nullcontext():
        return _swap_with_rejection(reader,writer,job_id,token=token,new_id=new_id,transport=transport,key=key,new_task_id=new_task_id,writer_result=writer_result,knowledge=knowledge,provider_fixture=provider_fixture,bundle=bundle)

def _swap_with_rejection(reader,writer,job_id,*,token,new_id,transport,key,new_task_id,writer_result,knowledge,provider_fixture,bundle):
    from postgres_recovery_provider import CachedRejection,verified_completed
    try:
        return _swap_fixture(reader,writer,job_id,token=token,new_id=new_id,transport=transport,key=key,new_task_id=new_task_id,writer_result=writer_result,knowledge=knowledge,provider_fixture=provider_fixture,bundle=bundle)
    except (FINAL.Rejected,CachedRejection) as exc:
        if provider_fixture is None:raise
        if isinstance(exc,CachedRejection):
            with bundle.verify_current():
                return record_fixture_generation_failure(writer,job_id,token=token,reason="recovery_ai_copy_invalid",cached_digest=exc.digest,bundle=bundle)
        # Only a completed, audited result can release a paid-generation
        # claim. Uncertain transport or database errors are not rejections.
        with writer.transaction(read_only=True) as c:
            claim=c.execute("SELECT snapshot FROM recovery_draft_claims WHERE job_id=%s AND claim_token=%s",(job_id,token)).fetchone()
            if not claim:raise RuntimeError("recovery_generation_claim_mismatch")
        proof=verified_completed(provider_fixture,job_id,token,claim[0]["customer_id"])
        with bundle.verify_current():
            return record_fixture_generation_failure(writer,job_id,token=token,reason="recovery_ai_copy_invalid",
                rejection=(proof["rejection_digest"],exc.outcome,"; ".join(exc.reasons)),bundle=bundle)

def _swap_fixture(reader,writer,job_id,*,token,new_id=None,transport,key,new_task_id=None,writer_result=None,knowledge=None,provider_fixture=None,bundle=None):
    # Fixed synthetic content, no caller-supplied AI evidence or arbitrary
    # creator. The canonical writer remains a separate integration blocker.
    if new_id is not None and (not isinstance(new_id,str) or not new_id.startswith("EML-fixture-swap-")):
        raise PermissionError("Synthetic draft ID required")
    before,receipts=read_admission(reader,job_id,transport=transport,key=key)
    if new_task_id is not None and not new_task_id.startswith("TSK-fixture-recovery-"):
        raise PermissionError("Synthetic task ID required")
    with writer.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing recovery swap privileges")
    proposal=None
    if writer_result is not None or provider_fixture is not None:
        if writer_result is not None and provider_fixture is not None:raise ValueError("Choose one synthetic writer source")
        # Check the durable permit before running the synthetic model adapter.
        with writer.transaction(read_only=True) as c:
            claim=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone()
            if not claim or claim[0]!=token or claim[1]!=_stable(before):raise RuntimeError("recovery_generation_claim_mismatch")
        with bundle.verify_current():
            context,signals,history,legacy,copy_digest,prepared,copy_customer,copy_person,copy_model=prepare_copy_writer_isolated(reader,before["customer_id"],owner=before["owner_user_id"],
                                     contact=before["selected_contact_id"],as_of=before["job_updated_at"],knowledge=knowledge)
            bundle.check()
        # Original non-trial COPY strategy and fingerprint, with the
        # same active three-layer projection as the SQLite entrypoint.
        trace={}
        def provider(payload):
            if provider_fixture is None:return writer_result
            from postgres_recovery_provider import generate
            return generate(provider_fixture,reader,writer,before,token,payload,copy_digest=copy_digest,source_revision=bundle.revision)
        try:
            proposal=ADAPTER.generate_prepared(context,legacy,
                legacy_provider=provider,engagement=lambda:signals,trace=trace)
        except SALES.WriterError as exc:
            if provider_fixture is not None and trace.get("three_layer_result_received"):
                raise FINAL.Rejected(trace.get("three_layer_hard_errors") or [str(exc)],outcome="provider_copy_rejected") from exc
            raise RuntimeError("recovery_three_layer_fact_review_rejected") from exc
    with bundle.verify_current() if bundle else nullcontext(), writer.transaction() as c:
        port=RecoverySwapPort(c)
        # Bound waits on the existing locks; the final fact fence itself is
        # NOWAIT. Any contention aborts this transaction, retaining the claim.
        c.execute("SET LOCAL lock_timeout='500ms'")
        approval=PostgresApprovalRepository(c)
        approval.lock()
        port.qev_repo.admission_lock()
        from postgres_writer_consistency import acquire
        acquire(c)
        claim=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone()
        if not claim or claim[0]!=token:raise RuntimeError("recovery_generation_claim_mismatch")
        after=inspect_port(port,job_id,admission=True,approval=approval,receipt_fn=lambda conn,uid,eid:receipts[(uid,eid)])
        if _stable(before)!=_stable(after) or claim[1]!=_stable(after):
            raise RuntimeError("recovery_generation_snapshot_changed")
        if proposal is not None:
            current_context,current_signals,current_history,current_legacy,current_digest,current_prepared,current_customer,current_person,_=prepare_copy_writer(c,ContextPort(c,base=port),after["customer_id"],owner=after["owner_user_id"],
                contact=after["selected_contact_id"],as_of=after["job_updated_at"],knowledge=knowledge,model=copy_model)
            if current_context.context_hash!=proposal["three_layer_context_hash"] or current_signals!=signals or current_history!=history or current_legacy!=legacy or current_digest!=copy_digest:raise RuntimeError("recovery_writer_context_changed")
            import lanjing_verified_research_outreach_service as COPY
            subject,body,origin=COPY.review_copy_proposal(c,current_customer,current_person,proposal,current_prepared,
                historical=current_history["full_historical_relationship"],warm_context={},rejection_info=trace,
                record_yield=False,repository=ContextPort(c,base=port))
            if origin!="ai_provider" or not subject or not body:
                raise FINAL.Rejected(trace.get("reasons") or [origin],outcome="provider_copy_rejected")
            proposal={**proposal,"suggested_subject":subject,"suggested_body":body}
        old=dict(port.parent(after["old_email_id"])) if after["old_email_id"] else None
        purpose=after["verification_reason"]==P.REASON
        job=dict(port.job(job_id))
        person=R._revalidated_writing_contact(c,job,repository=port)
        customer=dict(port._read("SELECT "+port.customer_fields+" FROM customers WHERE id=%s",job["customer_id"]).fetchone())
        stamp=R.nowstr()
        from postgres_display_ids import next_display_id
        if new_id is None:new_id=next_display_id(c,"email_outbox")
        if old:
            n=c.execute("""UPDATE email_outbox SET status='cancelled',approval_status='revoked',
                approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,updated_at=%s
                WHERE id=%s AND status=%s AND content_hash=%s AND updated_at=%s
                AND approved_at IS NULL AND scheduled_at IS NULL AND sent_at IS NULL
                AND smtp_message_id IS NULL AND email_mcp_msgid IS NULL""",
                (stamp,old["id"],old["status"],old["content_hash"],old["updated_at"])).rowcount
            if n!=1:raise RuntimeError("recovery_original_cas_failed")
            task_id=old["task_id"]
        elif after["original_task_id"]:
            task_id=after["original_task_id"]
        else:
            if not new_task_id:new_task_id=next_display_id(c,"tasks")
            task_id=new_task_id
            c.execute("""INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,
                task_type,processing_state,requires_approval,note,created_at,updated_at)
                VALUES(%s,%s,%s,%s,'waiting','B','open',0,'first_touch','awaiting_email_approval',1,%s,%s,%s)""",
                (task_id,job["customer_id"],"审核已验证的新采购联系人开发信",stamp,
                "QEV 无效收件人恢复；由原有三层 AI Writer 起草；新联系人独立首封，需要本人审核，严禁自动发送（隔离合成测试）",stamp,stamp))
        # Reuse the canonical writer's final lifecycle and generic-recipient
        # guards, after cancelling the old draft, just as the SQLite path.
        if not CLS.automatic_outreach_guard(c,job["customer_id"],repository=port.lifecycle)["allowed"]:
            raise RuntimeError("recovery_canonical_lifecycle_blocked")
        if not any(m["status"] in ("sent","sent_archive_failed") for m in port.recent_mail(job["customer_id"])):
            from lanjing_generic_recipient_review import before_new_cold_draft
            if not before_new_cold_draft(c,job["customer_id"],person["email"],repository=port)["allowed"]:
                raise RuntimeError("recovery_canonical_generic_blocked")
        sender=SENDER.ai_sender_context(c,job["customer_id"],repository=port.identity_store)
        subject=proposal["suggested_subject"] if proposal else "Synthetic recovery fixture"
        body=proposal["suggested_body"] if proposal else "Synthetic test only; never send."
        if FIRST.copy_errors(subject,body):raise RuntimeError("fixture_copy_invalid")
        ai=R._recovery_draft_payload(job,person,old,sender,subject,body,
            {"mode":"fixture","effective_model":"fixture"}, {},purpose=purpose)
        # Do not forge a real provider result or receipt in test data.
        ai["metadata"].update(synthetic_fixture=True,copy_origin="synthetic_fixture")
        if proposal is not None:
            ai["metadata"]["three_layer_context_hash"]=proposal["three_layer_context_hash"]
            ai["metadata"]["writing_decision"]=proposal["writing_decision"]
            ai["metadata"]["three_layer_model_input_bytes"]=trace["three_layer_model_input_bytes"]
            ai["metadata"]["copy_context_digest"]=copy_digest
            ai["metadata"]["writer_source_revision"]=bundle.revision
            for field in ("commercial_writing_review","buyer_product_decision","grounded_copy_evidence","subject_review"):
                if field in trace:ai["metadata"][field]=trace[field]
            if provider_fixture is not None:
                audit=proposal.get("_provider_audit") or {}
                ai["metadata"]["synthetic_provider_receipt"]={k:audit.get(k) for k in ("audit_id","result_receipt_id","provider_profile_id","result_delivery_source","synthetic_fixture")}
        timing=AWS._safe_send_time(customer,"email")
        text,html=AWS._canonical_email_copy(ai["body"].strip())
        fields=AWS._canonical_email_fields(person,ai,timing,text,html)
        fields=SENDER._personalized_legacy_copy(fields,sender["signature"])
        if sender["signature"]["signature_text"] not in fields["body_text"] or sender["signature"]["signature_html"] not in fields["body_html"]:
            raise RuntimeError("recovery_canonical_signature_missing")
        if sender["user_id"]!="usr_alex" and ("Alex Li" in fields["subject"] or "Alex Li" in fields["body_text"]):
            raise RuntimeError("recovery_canonical_wrong_sender")
        row=dict(fields,id=new_id,customer_id=job["customer_id"],contact_id=person["id"],task_id=task_id,
            references_json="[]",status="awaiting_approval",approval_status="awaiting_approval",
            created_at=stamp,updated_at=stamp,sales_owner_user_id=sender["user_id"],mailbox_account_id=sender["mailbox_account_id"],
            sender_identity_hash=MAIL.sender_snapshot_hash({"id":sender["mailbox_account_id"],"address_normalized":sender["sender_email"]}),
            signature_snapshot_hash=sender["signature_hash"],ai_provider="fixture",ai_model="fixture",
            ai_prompt_version=ai["prompt_version"],ai_context_hash=proposal["three_layer_context_hash"] if proposal else None,
            ai_metadata_json=json.dumps(AWS._email_draft_metadata(ai,timing),ensure_ascii=False))
        row["content_hash"]=EOS.compute_content_hash(row)
        if EOS.outbound_closing_errors(row,conn=c,identity_repository=port.identity_store):
            raise RuntimeError("recovery_canonical_closing_invalid")
        sql,args=INSERT.bind(row,dialect="postgresql")
        c.execute(sql,args)
        mail=dict(port.parent(new_id))
        if (mail["customer_id"]!=job["customer_id"] or mail["contact_id"]!=person["id"]
            or R.QEV.normalize(mail["to_addr"])!=R.QEV.normalize(person["email"])
            or mail["status"]!="awaiting_approval" or mail["approval_status"]!="awaiting_approval"
            or any(mail.get(k) for k in ("approved_at","scheduled_at","sent_at","in_reply_to","reply_to_inbound_id","smtp_message_id","email_mcp_msgid"))
            or mail["references_json"] not in (None,"","[]") or EOS.compute_content_hash(mail)!=mail["content_hash"]):
            raise RuntimeError("recovery_new_draft_integrity_failed")
        if proposal is not None:
            # Review the persisted canonical draft, not raw model text.
            # Any rejection rolls back the new EML, task, old cancellation
            # and counters together. Synthetic fixed-copy fixtures are not
            # evidence of the original business-review path.
            reviewed={**row,**mail}
            FINAL.review(port,reviewed,knowledge=knowledge,
                provider_mode=(proposal.get("_provider_audit") or {}).get("provider_mode") or "codex")
        def audit(entity,eid,field,oldvalue,newvalue,reason,actor):
            def write(record):
                c.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))
            AUDIT.log_change(c,entity,eid,field,oldvalue,newvalue,reason=reason,actor=actor,write_row=write)
        if purpose:
            trial=port.trial(job["customer_id"])
            if trial:
                n=c.execute("""UPDATE crm_intake_trial_jobs SET contact_id=%s,outbox_id=%s,last_error='',updated_at=%s
                    WHERE customer_id=%s AND stage='awaiting_approval' AND outbox_id=%s""",
                    (person["id"],new_id,stamp,job["customer_id"],old["id"])).rowcount
                if n!=1:raise RuntimeError("recipient_purpose_intake_pointer_changed")
                audit("crm_intake_trial_jobs",job["customer_id"],"recipient_purpose_replacement",old["id"],new_id,P.REASON,P.ACTOR)
            n=c.execute("""UPDATE tasks SET processing_state='awaiting_email_approval',kind='waiting',
                is_send=0,requires_approval=1,next_worker_at=NULL,updated_at=%s
                WHERE id=%s AND customer_id=%s AND status='open' AND is_send=0""",(stamp,task_id,job["customer_id"])).rowcount
            if n!=1:raise RuntimeError("recipient_purpose_task_changed")
        elif after["original_task_id"]:
            dep=QDEP.active({"note":after["original_task_note"]})
            payload={**dep,"state":"draft_created","reason":"verified_alternative_draft","contact_id":person["id"],"email":R.QEV.normalize(person["email"])}
            n=c.execute("""UPDATE tasks SET processing_state='awaiting_email_approval',kind='waiting',is_send=0,
                requires_approval=1,next_worker_at=NULL,note=note||chr(10)||%s,updated_at=%s
                WHERE id=%s AND customer_id=%s AND status='open' AND is_send=0 AND note=%s""",
                (QDEP.PREFIX+json.dumps(payload,ensure_ascii=False,sort_keys=True),stamp,task_id,job["customer_id"],after["original_task_note"])).rowcount
            if n!=1:raise RuntimeError("recovery_original_task_changed")
        R._transition(c,job,"awaiting_approval","new_independent_verified_contact_awaits_human",
                      contact=person["id"],email_id=new_id,repository=port.qev_repo)
        if old:audit("email_outbox",old["id"],"status",old["status"],"cancelled","synthetic atomic replacement","qev_contact_recovery_worker")
        audit("email_outbox",new_id,"created",None,"awaiting_approval","synthetic atomic replacement","qev_contact_recovery_worker")
        if c.execute("DELETE FROM recovery_draft_claims WHERE job_id=%s AND claim_token=%s",(job_id,token)).rowcount!=1:
            raise RuntimeError("recovery_generation_claim_mismatch")
        if bundle:bundle.check()
    return {"created":True,"new_email_id":new_id,"old_email_id":old["id"] if old else None,"task_id":task_id,"synthetic_fixture":True,
            "approved":False,"scheduled":False,"sent":False}

def record_fixture_generation_failure(writer,job_id,*,token,reason,rejection=None,cached_digest=None,bundle=None):
    """Only a known synthetic generation failure, never an unknown outcome.

    No timeout/connection error is accepted as evidence of a failed Provider
    call. The production receipt reconciliation path is not implemented.
    """
    if os.environ.get("CRM_TEST_MODE")!="1" or reason not in ("recovery_ai_copy_provider_unavailable","recovery_ai_copy_invalid"):
        raise PermissionError("Confirmed synthetic failure required")
    with writer.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing recovery swap privileges")
    with writer.transaction() as c:
        port=RecoverySwapPort(c)
        c.execute("SET LOCAL lock_timeout='500ms'")
        PostgresApprovalRepository(c).lock()
        port.qev_repo.admission_lock()
        from postgres_writer_consistency import acquire
        acquire(c)
        claim=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone()
        if not claim or claim[0]!=token:raise RuntimeError("recovery_generation_claim_mismatch")
        job=port.job(job_id)
        snapshot=claim[1]
        if not job or job["new_email_id"] or any(job[k]!=snapshot[v] for k,v in (
            ("state","job_state"),("updated_at","job_updated_at"),("selected_contact_id","selected_contact_id"),
            ("owner_user_id","owner_user_id"),("draft_attempts","draft_attempts"),("last_draft_date","last_draft_date"))):
            raise RuntimeError("recovery_generation_snapshot_changed")
        if any(m["status"] not in ("cancelled","failed","sent","sent_archive_failed") and m["id"]!=snapshot["old_email_id"]
               for m in port.recent_mail(job["customer_id"])):
            raise RuntimeError("recovery_generation_unexpected_draft")
        if rejection is not None or cached_digest is not None:
            import provider_efficiency_guard as EFF
            from provider_audit_repository import ProviderAuditRepository
            repo=ProviderAuditRepository(c,dialect="postgresql")
            if rejection is not None:
                digest,outcome,detail=rejection
                EFF.mark(c,job["customer_id"],digest,outcome,reason=detail,task_name=YIELD_TASK,repository=repo)
            elif EFF.can_attempt(c,job["customer_id"],cached_digest,task_name=YIELD_TASK,repository=repo):
                raise RuntimeError("recovery_rejection_cache_changed")
        R._transition(c,dict(job),"retry_wait",reason,next_due=R.later(24*60),repository=port.qev_repo)
        n=c.execute("""UPDATE crm_contact_recovery_jobs SET draft_attempts=draft_attempts+1,last_draft_date=%s
            WHERE id=%s AND state='retry_wait' AND new_email_id IS NULL""",(R.nowstr()[:10],job_id)).rowcount
        if n!=1:raise RuntimeError("recovery_generation_failure_cas")
        if c.execute("DELETE FROM recovery_draft_claims WHERE job_id=%s AND claim_token=%s",(job_id,token)).rowcount!=1:
            raise RuntimeError("recovery_generation_claim_mismatch")
        if bundle:bundle.check()
    return {"created":False,"state":"retry_wait","claim_released":True,"synthetic_fixture":True,"sent":False}


def inspect_fixture_outcome(pool,job_id):
    """Read-only outcome reconciliation. Never returns a claim token or retries."""
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated reconciliation only")
    with pool.transaction(read_only=True) as c:
        evidence=RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing recovery swap privileges")
        evidence._check()
        job=c.execute("SELECT id,customer_id,state,selected_contact_id,new_email_id,owner_user_id FROM crm_contact_recovery_jobs WHERE id=%s",(job_id,)).fetchone()
        claim=c.execute("SELECT 1 FROM recovery_draft_claims WHERE job_id=%s",(job_id,)).fetchone()
        if not job:return {"outcome":"missing_job","retry_allowed":False}
        if claim:return {"outcome":"claim_present_requires_reconciliation","retry_allowed":False}
        if job["new_email_id"]:
            from postgres_recovery_draft_preflight import MAIL_FIELDS
            row=c.execute("SELECT "+MAIL_FIELDS+" FROM email_outbox WHERE id=%s",(job["new_email_id"],)).fetchone()
            if row:
                row=dict(row)
                if (job["state"]=="awaiting_approval" and row["customer_id"]==job["customer_id"]
                    and row["contact_id"]==job["selected_contact_id"] and row["sales_owner_user_id"]==job["owner_user_id"]
                    and row["status"]==row["approval_status"]=="awaiting_approval"
                    and EOS.compute_content_hash(row)==row["content_hash"]):
                    return {"outcome":"draft_committed","new_email_id":row["id"],"retry_allowed":False}
            return {"outcome":"draft_state_requires_reconciliation","retry_allowed":False}
        return {"outcome":"no_claim_or_draft","state":job["state"],"retry_allowed":False}
