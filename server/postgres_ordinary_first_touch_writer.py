"""Isolated original V3 first-touch claim -> Provider -> approval-only EML.

No production runtime activation, no real Provider or transport, no automatic
claim release on an uncertain outcome. The original IOAI result policy and
canonical renderer are shared; the PostgreSQL write owns its transaction.
"""
import hashlib
import json
import os
import fcntl
import agent_work_service as AWS
import initial_outreach_ai as IOAI
import prospect_first_touch_v3 as FT
import prospect_procurement_first_v3 as PROC
import prospect_post_promotion_v3 as POST
import prospect_product_readiness_v3 as PRODUCT
import multi_sales_email_policy as SENDER
import multi_sales_mailbox as MAIL
import email_outbox_service as EOS
import ai_writing_first_touch_adapter as ADAPTER
import lanjing_verified_research_outreach_service as COPY
import services as AUDIT
from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoverySwapPort,MAIL_FIELDS
from postgres_recovery_draft_swap import INSERT,AUDIT_COLUMNS
from postgres_recovery_provider import Fixture,Scope,TASK,_generate,current,verified_completed_path,CachedRejection,YIELD_TASK
from postgres_commercial_context import ContextPort,prepare_copy_writer
from postgres_writer_source_versions import SourceBundle
from postgres_writer_consistency import acquire
from postgres_worker_preflight import missing_prerequisites
from postgres_qev_gate import RecoverySwapEvidence
from postgres_display_ids import next_display_id
import postgres_recovery_final_review as FINAL
from postgres_ordinary_first_touch_claim import check_capacity,normalize_limits
from approval_repository import PostgresApprovalRepository
from provider_audit_repository import ProviderAuditRepository
import provider_efficiency_guard as EFF
import ai_sales_draft_service as SALES
import provider_result_receipt as RECEIPTS


def _claim(c,tid,token):
    row=c.execute("SELECT claim_token,claimed_at,snapshot FROM ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone()
    if not row or row[0]!=token:raise RuntimeError("ordinary_generation_claim_mismatch")
    return row[2],row[1]


def _prepare(port,s,stamp,knowledge):
    c=port.conn
    cid,tid,ct=s["customer_id"],s["task_id"],s["contact_id"]
    task=port._read("SELECT id,customer_id,note,updated_at,opportunity_id,status,is_send,processing_state FROM tasks WHERE id=%s",tid).fetchone()
    if not task or (task["customer_id"],task["note"],task["updated_at"],task["opportunity_id"],task["status"],task["is_send"],task["processing_state"])!=(cid,s["task_note"],stamp,None,"open",1,"prospect_draft_running"):
        raise RuntimeError("ordinary_task_changed")
    customer=port.first_touch_customer(cid)
    person=port.writing_contact({"customer_id":cid,"selected_contact_id":ct})
    if not customer or not person or customer["owner_user_id"]!=s["owner_user_id"]:
        raise RuntimeError("ordinary_recipient_or_owner_changed")
    stale=FT.recheck_claim(c,dict(customer),dict(person),tid,repository=port)
    if stale:raise RuntimeError(stale)
    if port.open_task_gate(tid) or PRODUCT.research_only_admission(c,cid,repository=port) or FT.v2_review_required(cid):
        raise RuntimeError("ordinary_research_or_gate_changed")
    if POST.enabled() and not POST.evidence(c,cid,repository=port.procurement)["ready"]:
        raise RuntimeError("business_evidence_review")
    linked=PROC.linked(c,cid,repository=port.procurement)
    if not linked or linked["id"]!=s["candidate_id"]:raise RuntimeError("ordinary_prospect_link_changed")
    result=prepare_copy_writer(c,ContextPort(c,base=port) if type(port) is RecoverySwapPort else ContextPort(c),cid,
        owner=s["owner_user_id"],contact=ct,as_of=s["as_of"],knowledge=knowledge,parallel_recipient=False)
    if result[0].context_hash!=s["context_hash"] or result[4]!=s["copy_context_digest"]:
        raise RuntimeError("ordinary_writer_context_changed")
    return result


class OrdinaryScope(Scope):
    def __init__(self,fixture,reader,writer,snapshot,token,stamp,bundle,knowledge):
        super().__init__(fixture,reader,writer,snapshot,token)
        self.stamp=stamp;self.bundle=bundle;self.knowledge=knowledge
    def receipt_path(self):
        key=hashlib.sha256(("ordinary:"+self.snapshot["task_id"]+":"+self.token).encode()).hexdigest()
        return self.fixture.root/"ordinary_provider_claim_receipts"/key
    def recipient(self,task,context):
        self.check()
        s=self.snapshot
        if task!=TASK:raise PermissionError("Ordinary first-touch task required")
        with self.writer.transaction(read_only=True) as c:
            if _claim(c,s["task_id"],self.token)!=(s,self.stamp):
                raise RuntimeError("ordinary_generation_claim_mismatch")
            check_capacity(c,PostgresApprovalRepository(c),s["customer_id"],s["owner_user_id"],normalize_limits(s.get("approval_limits")),own_claim=True)
        with self.bundle.verify_current(),self.reader.transaction(read_only=True) as c:
            result=_prepare(RecoveryDraftPort(c),s,self.stamp,self.knowledge)
            person=result[7];sender=result[5][1]
            who=context.get("contact") or {};company=context.get("customer") or context.get("prospect") or {}
            if ((company.get("id") or context.get("customer_id"))!=s["customer_id"]
                or (who.get("id") or context.get("contact_id"))!=s["contact_id"]
                or str(who.get("email") or "").strip().casefold()!=str(person["email"]).strip().casefold()
                or context.get("sender_identity")!=SENDER.writer_identity(sender)["sender_identity"]):
                raise RuntimeError("ordinary_provider_context_mismatch")
        self.context=context


def write_isolated(reader,writer,task_id,*,token,knowledge,provider_fixture):
    if os.environ.get("CRM_TEST_MODE")!="1" or type(provider_fixture) is not Fixture or current() is not None:
        raise PermissionError("Explicit isolated ordinary writer required")
    # Serialize one exact claim across generation and terminal settlement,
    # without keeping a DB transaction open across Provider execution.
    lockdir=provider_fixture.root/"ordinary_writer_locks"
    lockdir.mkdir(mode=0o700,exist_ok=True)
    key=hashlib.sha256((task_id+":"+token).encode()).hexdigest()
    with open(lockdir/key,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        try:
            return _write(reader,writer,task_id,token=token,knowledge=knowledge,provider_fixture=provider_fixture)
        except (FINAL.Rejected,CachedRejection) as exc:
            return _settle_rejection(reader,writer,task_id,token=token,knowledge=knowledge,fixture=provider_fixture,error=exc)
        except IOAI.AIP.ProviderQuotaError as exc:
            if not exc.fallback_safe:raise
            return _settle_rejection(reader,writer,task_id,token=token,knowledge=knowledge,fixture=provider_fixture,error=exc)


def _write(reader,writer,task_id,*,token,knowledge,provider_fixture):
    bundle=SourceBundle(knowledge)
    with writer.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing ordinary writer privileges")
        s,stamp=_claim(c,task_id,token)
    if bundle.revision!=s["source_revision"]:raise RuntimeError("ordinary_writer_source_changed")
    with bundle.pin():
        with bundle.verify_current(),reader.transaction(read_only=True) as c:
            prepared=_prepare(RecoveryDraftPort(c),s,stamp,knowledge)
        context,signals,history,legacy,digest,copy,customer,person,model=prepared
        scope=OrdinaryScope(provider_fixture,reader,writer,s,token,stamp,bundle,knowledge)
        trace={}
        try:
            proposal=ADAPTER.generate_prepared(context,legacy,legacy_provider=lambda payload:
                _generate(scope,payload,copy_digest=digest,source_revision=bundle.revision),
                engagement=lambda:signals,trace=trace)
        except SALES.WriterError as exc:
            # Only an audited completed result can become a known rejection.
            verified_completed_path(provider_fixture,scope.receipt_path(),s["customer_id"])
            raise FINAL.Rejected(trace.get("three_layer_hard_errors") or [str(exc)],outcome="provider_copy_rejected") from exc
        receipt=verified_completed_path(provider_fixture,scope.receipt_path(),s["customer_id"])
        if receipt["result"].get("_provider_audit")!=proposal.get("_provider_audit"):
            raise RuntimeError("ordinary_provider_receipt_unverified")
        with bundle.verify_current(),writer.transaction() as c:
            port=RecoverySwapPort(c)
            c.execute("SET LOCAL lock_timeout='500ms'")
            approval=port.approval_store()
            approval.lock()
            port.qev_repo.admission_lock()
            acquire(c)
            if _claim(c,task_id,token)!=(s,stamp):raise RuntimeError("ordinary_generation_claim_mismatch")
            check_capacity(c,approval,s["customer_id"],s["owner_user_id"],normalize_limits(s.get("approval_limits")),own_claim=True)
            fresh=_prepare(port,s,stamp,knowledge)
            if fresh[1:5]!=prepared[1:5]:raise RuntimeError("ordinary_writer_context_changed")
            current_context,_,current_history,current_legacy,_,current_copy,customer,person,_=fresh
            repo=ContextPort(c,base=port)
            sender=current_copy[1]
            from lanjing_generic_recipient_review import before_new_cold_draft
            if not before_new_cold_draft(c,s["customer_id"],person["email"],repository=port)["allowed"]:
                raise RuntimeError("better_contact_requires_review")
            # Original IOAI deterministic output policy, not a new text gate.
            ai=IOAI.validate_generated(proposal,current_legacy,IOAI._hash(current_legacy),
                IOAI.AIP.provider_status(),sender,"email",bool(current_copy[-1]),
                known_codes=lambda:IOAI._all_known_codes(c,repository=repo))
            if not ai["ok"]:raise FINAL.Rejected(ai["metadata"]["risk_flags"],outcome="provider_copy_rejected")
            subject,body,origin=COPY.review_copy_proposal(c,customer,person,proposal,current_copy,
                historical=current_history["full_historical_relationship"],warm_context={},rejection_info=trace,
                record_yield=False,repository=repo)
            if origin!="ai_provider" or not subject or not body:
                raise FINAL.Rejected(trace.get("reasons") or [origin],outcome="provider_copy_rejected")
            ai.update(subject=subject,body=body)
            audit=proposal.get("_provider_audit") or {}
            if not audit.get("synthetic_fixture") or not audit.get("audit_persisted"):raise RuntimeError("ordinary_provider_receipt_unverified")
            ai["metadata"].update(synthetic_fixture=True,copy_origin="synthetic_fixture",
                three_layer_context_hash=context.context_hash,copy_context_digest=digest,writer_source_revision=bundle.revision,
                ordinary_claim_token_sha256=hashlib.sha256(token.encode()).hexdigest(),
                synthetic_provider_receipt={k:audit.get(k) for k in ("audit_id","result_receipt_id","provider_profile_id","result_delivery_source","synthetic_fixture")})
            # Original canonical outbox rendering, employee identity freeze
            # and approval-only fields. Never call the SQLite persistence.
            timing=AWS._safe_send_time(customer,"email")
            text,html=AWS._canonical_email_copy(ai["body"].strip())
            fields=AWS._canonical_email_fields(person,ai,timing,text,html)
            fields=SENDER._personalized_legacy_copy(fields,sender["signature"])
            eid=next_display_id(c,"email_outbox")
            now=AWS.now_str()
            row=dict(fields,id=eid,customer_id=s["customer_id"],contact_id=s["contact_id"],task_id=task_id,
                references_json="[]",status="awaiting_approval",approval_status="awaiting_approval",created_at=now,updated_at=now,
                sales_owner_user_id=sender["user_id"],mailbox_account_id=sender["mailbox_account_id"],
                sender_identity_hash=MAIL.sender_snapshot_hash({"id":sender["mailbox_account_id"],"address_normalized":sender["sender_email"]}),
                signature_snapshot_hash=sender["signature_hash"],ai_provider="fixture",ai_model="fixture",
                ai_prompt_version=IOAI.AIP.INITIAL_OUTREACH_PROMPT_VERSION,ai_context_hash=context.context_hash,
                ai_metadata_json=json.dumps(AWS._email_draft_metadata(ai,timing),ensure_ascii=False))
            row["content_hash"]=EOS.compute_content_hash(row)
            sql,args=INSERT.bind(row,dialect="postgresql")
            c.execute(sql,args)
            persisted=dict(port.parent(eid))
            if (persisted["status"]!="awaiting_approval" or persisted["approval_status"]!="awaiting_approval"
                or persisted["task_id"]!=task_id or persisted["contact_id"]!=s["contact_id"]
                or any(persisted.get(k) for k in ("approved_at","scheduled_at","sent_at","in_reply_to","reply_to_inbound_id","smtp_message_id","email_mcp_msgid"))
                or EOS.compute_content_hash(persisted)!=row["content_hash"]):
                raise RuntimeError("ordinary_new_draft_integrity_failed")
            FINAL.review(port,{**row,**persisted},knowledge=knowledge,provider_mode=audit.get("provider_mode") or "codex")
            # Original FT.finish success state, retaining source marker.
            n=c.execute("""UPDATE tasks SET processing_state='awaiting_approval',updated_at=%s
                WHERE id=%s AND customer_id=%s AND status='open' AND processing_state='prospect_draft_running'
                AND updated_at=%s AND note=%s""",(now,task_id,s["customer_id"],stamp,s["task_note"])).rowcount
            if n!=1:raise RuntimeError("ordinary_task_changed")
            def write(record):
                c.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))
            AUDIT.log_change(c,"email_outbox",eid,"created",None,"awaiting_approval",reason="synthetic original V3 first touch",actor="agent",write_row=write)
            AWS._resolve_initial_ai_alert(c,s["candidate_id"],repository=port.qev_repo)
            if c.execute("DELETE FROM ordinary_first_touch_claims WHERE task_id=%s AND claim_token=%s",(task_id,token)).rowcount!=1:
                raise RuntimeError("ordinary_generation_claim_mismatch")
            bundle.check()
    return {"created":True,"outbox_id":eid,"task_id":task_id,"synthetic_fixture":True,"approved":False,"scheduled":False,"sent":False}


def _settle_rejection(reader,writer,task_id,*,token,knowledge,fixture,error):
    """Settle only proven terminal outcomes, never a transport/commit unknown."""
    bundle=SourceBundle(knowledge)
    with writer.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        s,stamp=_claim(c,task_id,token)
    if bundle.revision!=s["source_revision"]:raise RuntimeError("ordinary_writer_source_changed")
    scope=OrdinaryScope(fixture,reader,writer,s,token,stamp,bundle,knowledge)
    quota=isinstance(error,IOAI.AIP.ProviderQuotaError)
    cached=isinstance(error,CachedRejection)
    if quota:
        try:state=RECEIPTS._read_json(scope.receipt_path()/"state.json")
        except (OSError,ValueError):raise error
        if not state or state.get("key")!=scope.receipt_path().name or state.get("status")!="quota_refused" or state.get("reason")!="recovery_definitive_quota_or_no_call":
            raise error
    elif not cached:
        proof=verified_completed_path(fixture,scope.receipt_path(),s["customer_id"])
        if proof["rejection_digest"]!=s["copy_context_digest"]:raise RuntimeError("ordinary_rejection_digest_changed")
    with bundle.pin(),bundle.verify_current(),writer.transaction() as c:
        port=RecoverySwapPort(c)
        c.execute("SET LOCAL lock_timeout='500ms'")
        port.approval_store().lock()
        port.qev_repo.admission_lock()
        acquire(c)
        if _claim(c,task_id,token)!=(s,stamp):raise RuntimeError("ordinary_generation_claim_mismatch")
        fresh=_prepare(port,s,stamp,knowledge)
        repo=ProviderAuditRepository(c,dialect="postgresql")
        digest=s["copy_context_digest"]
        if cached:
            if error.digest!=digest or EFF.can_attempt(c,s["customer_id"],digest,task_name=YIELD_TASK,repository=repo):
                raise RuntimeError("ordinary_rejection_cache_changed")
        elif not quota:
            EFF.mark(c,s["customer_id"],digest,error.outcome,reason="; ".join(error.reasons),task_name=YIELD_TASK,repository=repo)
        reason="provider_quota_wait" if quota else "safety_block"
        target="idle" if quota else "needs_human"
        now=AWS.now_str()
        n=c.execute("""UPDATE tasks SET processing_state=%s,updated_at=%s,note=%s
            WHERE id=%s AND customer_id=%s AND status='open' AND processing_state='prospect_draft_running'
            AND updated_at=%s AND note=%s""",(target,now,s["task_note"]+"\nv3_first_touch_result="+reason,task_id,s["customer_id"],stamp,s["task_note"])).rowcount
        if n!=1:raise RuntimeError("ordinary_task_changed")
        if not quota:
            AWS._persist_initial_ai_alert(c,fresh[6],s["candidate_id"],"email",
                {"failure_kind":"safety_block","blocked":"provider_copy_rejected" if not cached else "provider_copy_rejected_cached"},
                repository=port.qev_repo)
            from postgres_initial_human_gate import InitialHumanGatePort
            reasons=(repo.copy_attempt(s["customer_id"],YIELD_TASK)["reason"] if cached else "；".join(error.reasons))
            AWS._ensure_human_gate_task(c,s["customer_id"],s["candidate_id"],
                "AI 首轮开发文案需要人工复核："+str(reasons or ""),
                evidence={"task_id":task_id},repository=InitialHumanGatePort(c))
        def write(record):
            c.execute("INSERT INTO change_log ("+",".join(AUDIT_COLUMNS)+") VALUES ("+",".join(["%s"]*len(AUDIT_COLUMNS))+")",tuple(record[k] for k in AUDIT_COLUMNS))
        AUDIT.log_change(c,"tasks",task_id,"processing_state","prospect_draft_running",target,reason=reason,actor="agent",write_row=write)
        if c.execute("DELETE FROM ordinary_first_touch_claims WHERE task_id=%s AND claim_token=%s",(task_id,token)).rowcount!=1:
            raise RuntimeError("ordinary_generation_claim_mismatch")
        bundle.check()
    return {"created":False,"blocked":reason,"state":target,"claim_released":True,"synthetic_fixture":True,"sent":False}


def inspect_outcome(pool,task_id,*,token):
    """Read-only reconciliation; never release a claim or retry a Provider."""
    if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("Isolated ordinary outcome only")
    with pool.transaction(read_only=True) as c:
        RecoverySwapEvidence(c)
        if missing_prerequisites(c,"qev_draft_swap"):raise PermissionError("Missing ordinary writer privileges")
        claim=c.execute("SELECT claim_token FROM ordinary_first_touch_claims WHERE task_id=%s",(task_id,)).fetchone()
        if claim:
            if claim[0]!=token:raise PermissionError("Ordinary claim token mismatch")
            return {"outcome":"claim_present_requires_reconciliation","retry_allowed":False}
        rows=c.execute("SELECT "+MAIL_FIELDS+",ai_provider FROM email_outbox WHERE task_id=%s",(task_id,)).fetchall()
        if len(rows)==1:
            row=dict(rows[0])
            meta=json.loads(row["ai_metadata_json"] or "{}")
            task=c.execute("SELECT processing_state FROM tasks WHERE id=%s",(task_id,)).fetchone()
            if (meta.get("ordinary_claim_token_sha256")==hashlib.sha256(token.encode()).hexdigest()
                and meta.get("synthetic_provider_receipt",{}).get("synthetic_fixture") is True
                and row["ai_provider"]=="fixture" and row["status"]==row["approval_status"]=="awaiting_approval"
                and not any(row.get(k) for k in ("approved_at","scheduled_at","sent_at","smtp_message_id","email_mcp_msgid"))
                and task and task[0]=="awaiting_approval" and EOS.compute_content_hash(row)==row["content_hash"]):
                return {"outcome":"committed","outbox_id":row["id"],"retry_allowed":False}
        return {"outcome":"unresolved","retry_allowed":False}
