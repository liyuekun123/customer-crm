"""Isolated recovery Provider bridge: original routing, circuit and receipts.
No live subprocess or HTTP transport is permitted in this scope.
"""
from contextlib import contextmanager
from postgres_provider_scope import _SCOPE,current
from pathlib import Path
from types import SimpleNamespace
import hashlib
import fcntl
import json
import os
import httpx
from postgres_recovery_draft_claim import _stable
from postgres_recovery_draft_preflight import RecoveryDraftPort
from postgres_provider_audit import audit_scope
import lanjing_qev_contact_recovery as R
import provider_result_receipt as RECEIPTS

TASK="generate_initial_outreach_v1"

class Fixture:
    def __init__(self,root,audit_pool,transport):
        self.root=Path(root).resolve()
        if (os.environ.get("CRM_TEST_MODE")!="1" or type(transport) is not httpx.MockTransport
            or not self.root.name.startswith("crm-pg-rehearsal-") or not (self.root/"REHEARSAL_ONLY").is_file()):
            raise PermissionError("Private synthetic Provider required")
        self.audit_pool=audit_pool
        self.transport=transport

class Scope:
    def __init__(self,fixture,reader,writer,snapshot,token):
        self.fixture=fixture;self.reader=reader;self.writer=writer
        self.snapshot=snapshot;self.token=token;self.context=None;self.responses=[]
        self.replayed=False
    def receipt_path(self):return claim_receipt(self.fixture,self.snapshot["job_id"],self.token)
    def check(self):
        import email_ai_provider as A
        import agent_writing_entrypoints as AGENT
        from database_engine_config import selected_engine
        if (os.environ.get("CRM_TEST_MODE")!="1" or selected_engine()!="postgresql"
            or A.MODE!="codex" or A.RUNTIME_SETTINGS_PATH.resolve().parent!=self.fixture.root
            or not A._routed_mode() or AGENT.active()):
            raise PermissionError("Isolated recovery Provider configuration required")
    def recipient(self,task,context):
        self.check()
        s=self.snapshot
        person=context.get("contact") or {}
        customer=context.get("customer") or context.get("prospect") or {}
        if (task!=TASK or (customer.get("id") or context.get("customer_id"))!=s["customer_id"]
            or R.QEV.normalize(person.get("email"))!=s["selected_email"]
            or (person.get("id") or context.get("contact_id"))!=s["selected_contact_id"]):
            raise R.QEV.VerificationBlocked("recovery_provider_context_mismatch")
        with self.writer.transaction(read_only=True) as c:
            claim=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(s["job_id"],)).fetchone()
            if not claim or claim[0]!=self.token or claim[1]!=_stable(s):
                raise RuntimeError("recovery_generation_claim_mismatch")
        with self.reader.transaction(read_only=True) as c:
            port=RecoveryDraftPort(c)
            job=port.job(s["job_id"])
            if not job or any(job[k]!=s[v] for k,v in (("state","job_state"),("updated_at","job_updated_at"),("owner_user_id","owner_user_id"),("selected_contact_id","selected_contact_id"))):
                raise RuntimeError("recovery_generation_snapshot_changed")
            customer=port.customer(s["customer_id"])
            if not customer or customer["owner_user_id"]!=s["owner_user_id"] or customer["excluded"] or customer["merged_into"]:
                raise RuntimeError("recovery_provider_customer_changed")
            actual=R._revalidated_writing_contact(c,job,repository=port)
            if R.QEV.normalize(actual["email"])!=s["selected_email"]:
                raise R.QEV.VerificationBlocked("recovery_provider_recipient_changed")
            import multi_sales_email_policy as SENDER
            sender=SENDER.ai_sender_context(c,s["customer_id"],repository=port.identity_store)
            if (not sender or {k:sender[k] for k in s["sender_binding"]}!=s["sender_binding"]
                or sender["sender_email"]!=s["sender_email"] or sender["sender_display_name"]!=s["sender_display_name"]
                or context.get("sender_identity")!=SENDER.writer_identity(sender)["sender_identity"]):
                raise RuntimeError("recovery_provider_sender_changed")
        self.context=context
    def mock(self,route,payload):
        if self.context is None:raise PermissionError("Provider recipient not checked")
        self.recipient(TASK,self.context)
        # MockTransport only; no endpoint credentials or network.
        with httpx.Client(transport=self.fixture.transport,trust_env=False) as client:
            response=client.post("https://fixture.invalid/"+route,json=payload)
            self.responses.append(response.status_code)
            return response
    def native(self,args,**kwargs):
        result=Path(args[args.index("-o")+1]).resolve()
        if self.fixture.root not in result.parents:raise PermissionError("Private receipt output required")
        response=self.mock("codex",{"prompt":kwargs["input"]})
        if response.status_code==429:
            stream=kwargs["stdout"]
            if hasattr(stream,"write"):
                stream.write(json.dumps({"type":"turn.failed","error":{"message":"quota exhausted"}})+"\n")
            return SimpleNamespace(returncode=1,stderr="quota exhausted")
        if response.status_code!=200:return SimpleNamespace(returncode=1,stderr="synthetic transport failure")
        RECEIPTS._write_atomic(result,response.content)
        return SimpleNamespace(returncode=0,stderr="")
    def compatible(self,profile,messages):
        import email_ai_provider as A
        response=self.mock(profile["id"],{"messages":messages})
        if response.status_code==429:raise A.CompatibleQuotaRefusal("quota exhausted")
        if response.status_code!=200:raise A.EmailAIError("synthetic transport failure")
        return response.text

YIELD_TASK=TASK+":central_copy_gate"
YIELD_FIELDS="customer_id,task_name,evidence_hash,guard_version,last_outcome,reason,rejected_count,attempt_count,accepted_count,drafted_count,last_attempt_at,next_retry_at"

class CachedRejection(RuntimeError):
    def __init__(self,digest):
        self.digest=digest
        super().__init__("identical_source_rejected_by_central_gate")

def claim_receipt(fixture,job_id,token):
    key=hashlib.sha256(("recovery:"+str(job_id)+":"+token).encode()).hexdigest()
    return fixture.root/"recovery_provider_claim_receipts"/key

def verified_completed(fixture,job_id,token,customer_id):
    # Inspection only: never reserve or recover an uncertain result here.
    if type(fixture) is not Fixture or os.environ.get("CRM_TEST_MODE")!="1":
        raise PermissionError("Explicit isolated Provider required")
    return verified_completed_path(fixture,claim_receipt(fixture,job_id,token),customer_id)


def verified_completed_path(fixture,path,customer_id):
    if type(fixture) is not Fixture or os.environ.get("CRM_TEST_MODE")!="1" or path.parent.parent!=fixture.root:
        raise PermissionError("Explicit isolated Provider receipt required")
    meta=RECEIPTS._read_json(path/"state.json")
    raw=(path/"receipt.json").read_bytes()
    if (meta.get("status")!="completed" or meta.get("key")!=path.name
        or hashlib.sha256(raw).hexdigest()!=meta.get("receipt_sha256")):
        raise RuntimeError("recovery_provider_receipt_unverified")
    receipt=json.loads(raw)
    if receipt.get("input_hash")!=path.with_name(path.name+".input").read_text():
        raise RuntimeError("recovery_provider_input_changed")
    audit=receipt["result"].get("_provider_audit") or {}
    if not audit.get("synthetic_fixture") or not audit.get("audit_persisted"):
        raise RuntimeError("recovery_provider_receipt_unverified")
    with audit_scope(fixture.audit_pool):
        with fixture.audit_pool.transaction(read_only=True) as c:
            proof=c.execute("SELECT receipt_source,receipt_id,status,customer_id FROM provider_call_audit WHERE id=%s",(audit.get("audit_id"),)).fetchone()
            if not proof or tuple(proof)!=("synthetic_fixture",audit.get("result_receipt_id"),"completed",customer_id):
                raise RuntimeError("recovery_provider_cached_audit_unverified")
    return receipt

def generate(fixture,reader,writer,snapshot,token,context,*,copy_digest,source_revision):
    import email_ai_provider as A
    if type(fixture) is not Fixture or current() is not None:raise PermissionError("Explicit isolated Provider required")
    scope=Scope(fixture,reader,writer,snapshot,token)
    return _generate(scope,context,copy_digest=copy_digest,source_revision=source_revision)


def _generate(scope,context,*,copy_digest,source_revision):
    import email_ai_provider as A
    fixture,writer,snapshot,token=scope.fixture,scope.writer,scope.snapshot,scope.token
    if type(fixture) is not Fixture or current() is not None:raise PermissionError("Explicit isolated Provider required")
    scope.recipient(TASK,context)
    # Bind one durable generation claim to exactly one logical input.
    # Unknown output remains quarantined, even if the caller changes prompts.
    key=scope.receipt_path().name
    rejection=copy_digest
    if not isinstance(rejection,str) or len(rejection)!=64:raise ValueError("Original COPY fingerprint required")
    from provider_audit_repository import ProviderAuditRepository
    import provider_efficiency_guard as EFF
    if not isinstance(source_revision,str) or len(source_revision)!=64:raise ValueError("Writer source revision required")
    digest=hashlib.sha256(json.dumps({"context":context,"source_revision":source_revision},sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    base=scope.receipt_path().parent
    base.mkdir(mode=0o700,exist_ok=True)
    # Keep the input binding across proven quota-refused rearming.
    with open(base/("."+key+".binding-lock"),"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        binding=base/(key+".input")
        if not binding.exists():RECEIPTS._write_atomic(binding,digest.encode())
        if binding.read_text()!=digest:raise RuntimeError("recovery_provider_input_changed")
        if isinstance(scope,TrialScope):
            scope.record_customer(base,key)
            scope.check_cross_attempt_uncertain(base,key)
    if not A.provider_enabled():raise A.ProviderPausedError("Provider paused")
    path,cached,_=RECEIPTS.reserve(base,key,schema={"type":"object"},max_bytes=A.CODEX_MAX_OUTPUT,allow_new=True)
    if cached is not None:
        scope.replayed=True
        if cached.get("input_hash")!=digest:raise RuntimeError("recovery_provider_input_changed")
        if cached.get("cached_rejection")==rejection:
            raise CachedRejection(rejection)
        result=cached["result"]
        audit=result.get("_provider_audit") or {}
        _,routes=A._priority_routes(TASK)
        if audit.get("provider_profile_id") not in {r[0] for r in routes}:
            raise RuntimeError("recovery_provider_cached_route_changed")
        with audit_scope(fixture.audit_pool):
            with fixture.audit_pool.transaction(read_only=True) as c:
                proof=c.execute("SELECT receipt_source,receipt_id,status,customer_id FROM provider_call_audit WHERE id=%s",(audit.get("audit_id"),)).fetchone()
                if not proof or tuple(proof)!=("synthetic_fixture",audit.get("result_receipt_id"),"completed",snapshot["customer_id"]):
                    raise RuntimeError("recovery_provider_cached_audit_unverified")
        return result
    # Only a newly reserved request can become a no-call rejection.
    # An earlier uncertain receipt must win over any later cache entry.
    try:
        with writer.transaction(read_only=True) as c:
            allowed=EFF.can_attempt(c,snapshot["customer_id"],rejection,task_name=YIELD_TASK,
                repository=ProviderAuditRepository(c,dialect="postgresql"))
        if not allowed:
            RECEIPTS.commit(path,{"input_hash":digest,"cached_rejection":rejection},kind="rejected_without_provider_call")
            raise CachedRejection(rejection)
    except CachedRejection:raise
    except Exception:
        RECEIPTS.uncertain(path,"recovery_rejection_cache_unsettled")
        raise
    mark=_SCOPE.set(scope)
    try:
        with audit_scope(fixture.audit_pool):
            result=A.generate_initial_outreach(context)
            audit=result.get("_provider_audit") or {}
            if not audit.get("audit_persisted") or not audit.get("result_receipt_id") or not audit.get("synthetic_fixture"):
                raise RuntimeError("recovery_provider_receipt_unverified")
            RECEIPTS.commit(path,{"input_hash":digest,"rejection_digest":rejection,"result":result})
        return result
    except A.ProviderQuotaError as exc:
        if exc.fallback_safe and all(status==429 for status in scope.responses):
            RECEIPTS.quota_refused(path,"recovery_definitive_quota_or_no_call")
        else:RECEIPTS.uncertain(path,"recovery_provider_unsettled")
        raise
    except Exception:
        RECEIPTS.uncertain(path,"recovery_provider_unsettled")
        raise
    finally:_SCOPE.reset(mark)

# Private ordinary Intake Provider exercise. Reuse the original transport,
# audit and receipt implementation without creating a new Worker or claim.
def _trial_prepared(conn,cid,ct,knowledge,*,base=None):
    import lanjing_intake_trial_service as TRIAL
    import lanjing_verified_research_outreach_service as COPY
    import lanjing_initial_outreach_service as FIRST
    import lanjing_historical_referral_intelligence as REFERRAL
    import first_touch_evidence_brief as BRIEF
    import first_touch_business_quality as QUALITY
    import email_generation_preflight as PRE
    import lanjing_generic_recipient_review as GENERIC
    import approval_budget_service as BUDGET
    from postgres_recovery_draft_preflight import RecoverySwapPort
    from postgres_commercial_context import ContextPort
    base=base or RecoverySwapPort(conn);repo=ContextPort(conn,base=base)
    customer=TRIAL._entry(conn,cid,repository=base)
    job=base._read("SELECT customer_id,stage,attempts,updated_at,contact_id,outbox_id,next_attempt_at,last_error FROM crm_intake_trial_jobs WHERE customer_id=%s",cid).fetchone()
    person=base.writing_contact({"customer_id":cid,"selected_contact_id":ct})
    if not customer or not job or job["stage"] not in ("pending","retry") or job["outbox_id"] or not person:
        raise RuntimeError("Original ordinary trial context required")
    person=dict(person)
    if not str(person.get("source") or "").startswith("Agent官网研究:"):
        raise RuntimeError("Original official contact required")
    _,history=FIRST._facts(conn,cid,person["email"],require_link=False,repository=base.history_store(),knowledge=knowledge)
    errors=TRIAL._hard_errors(conn,customer,person,history,repository=base)
    if errors:raise RuntimeError("trial_hard_errors:"+",".join(errors))
    if not GENERIC.before_new_cold_draft(conn,cid,person["email"],repository=base)["allowed"]:
        raise RuntimeError("better_contact_requires_review")
    if not BUDGET.check(conn,"email",customer_id=cid,repository=base.approval_store())["allowed"]:
        raise RuntimeError("approval_cap_reached")
    admission=PRE.new_first_touch(conn,customer,person,parallel=True,check_generic=False,
        check_capacity=False,check_lifecycle=False,repository=base)
    if not admission["allowed"]:raise R.QEV.VerificationBlocked(admission["blocked"])
    pack=REFERRAL.provider_history_pack(history,company_domain=customer.get("domain") or "")
    scope=QUALITY.brief(conn,customer,repository=repo)
    if scope.get("commercial_role")=="industry_service_provider_research_first":
        raise RuntimeError("industrial_equipment_no_verified_additives_business")
    warm=TRIAL._trial_warm_context(customer,person,history_pack=pack,
        official=BRIEF.from_research(conn,cid,customer.get("domain"),repository=repo),scope=scope)
    prepared=COPY.prepare_copy_context(conn,customer,person,historical=pack,warm_context=warm,
        trial_inquiry_mode=True,repository=repo)
    if not prepared:raise RuntimeError("employee_sender_identity_not_ready")
    digest=COPY.copy_context_digest(conn,customer,person,pack,prepared,repository=repo)
    return customer,person,dict(job),warm,prepared,digest

class TrialScope(Scope):
    def __init__(self,fixture,writer,snapshot,bundle,knowledge):
        super().__init__(fixture,writer,writer,snapshot,str(snapshot["attempts"]))
        self.bundle=bundle;self.knowledge=knowledge
    def receipt_path(self):
        key=hashlib.sha256(("trial:"+self.snapshot["customer_id"]+":"+self.token).encode()).hexdigest()
        return self.fixture.root/"trial_provider_fixture_receipts"/key
    def record_customer(self,base,key):
        marker=base/(key+".customer")
        cid=str(self.snapshot["customer_id"])
        if not marker.exists():
            RECEIPTS._write_atomic(marker,cid.encode())
        elif marker.read_text()!=cid:
            raise RuntimeError("trial_provider_customer_mismatch")
    def check_cross_attempt_uncertain(self,base,current_key):
        cid=str(self.snapshot["customer_id"])
        for marker in sorted(base.glob("*.customer")):
            other_key=marker.name[:-len(".customer")]
            if other_key==current_key:
                continue
            try:
                if marker.read_text()!=cid:
                    continue
            except OSError:
                continue
            state_path=base/other_key/"state.json"
            if not state_path.is_file():
                continue
            try:
                meta=RECEIPTS._read_json(state_path)
            except (OSError,ValueError):
                raise RECEIPTS.OutcomeUncertain("Previous Provider call has unreadable receipt")
            if str(meta.get("status") or "") in ("running","uncertain"):
                raise RECEIPTS.OutcomeUncertain("Previous Provider call has uncertain receipt")
    def recipient(self,task,context):
        self.check()
        from multi_sales_email_policy import writer_identity
        s=self.snapshot
        with self.bundle.verify_current(),self.writer.transaction() as c:
            from postgres_recovery_draft_preflight import RecoverySwapPort
            from postgres_writer_consistency import acquire
            port=RecoverySwapPort(c);port.approval_store().lock();port.qev_repo.admission_lock();acquire(c)
            customer,person,job,warm,prepared,digest=_trial_prepared(c,s["customer_id"],s["selected_contact_id"],self.knowledge,base=port)
            if job!=s["job"] or digest!=s["copy_digest"]:
                raise RuntimeError("trial_provider_context_changed")
            who=context.get("contact") or {};company=context.get("customer") or context.get("prospect") or {}
            if (task!=TASK or (company.get("id") or context.get("customer_id"))!=customer["id"]
                or ((who.get("id") or context.get("contact_id")) not in (None,person["id"]))
                or (who.get("email") and R.QEV.normalize(who.get("email"))!=R.QEV.normalize(person["email"]))
                or (not (who.get("id") or context.get("contact_id")) and who!=prepared[0]["contact"])
                or context.get("sender_identity")!=writer_identity(prepared[1])["sender_identity"]):
                raise RuntimeError("trial_provider_context_mismatch")
        self.context=context

def _trial_yield_recorded(repo,cid,digest):
    row=repo.copy_attempt(cid,YIELD_TASK)
    return bool(row and row["evidence_hash"]==digest and row["last_outcome"] in ("accepted","provider_copy_rejected","approval_policy"))


def exercise_trial_provider(fixture,writer,cid,ct,*,knowledge):
    """Explicit ordinary synthetic Provider execution and original review.
    Not an automatic Worker: no production claim, draft settlement or retry.
    """
    import email_ai_provider as A
    import lanjing_verified_research_outreach_service as COPY
    import ai_writing_first_touch_adapter as ADAPTER
    import provider_efficiency_guard as EFF
    from provider_audit_repository import ProviderAuditRepository
    from postgres_recovery_history import IsolatedKnowledge
    from postgres_writer_source_versions import SourceBundle
    from postgres_recovery_draft_preflight import RecoverySwapPort
    from postgres_commercial_context import ContextPort,prepare_first_touch
    if type(fixture) is not Fixture or type(knowledge) is not IsolatedKnowledge or knowledge.path.parent!=fixture.root or not cid.startswith("trial-draft-fixture-"):
        raise PermissionError("Explicit private trial Provider fixture required")
    bundle=SourceBundle(knowledge);trace={}
    with bundle.pin():
        with bundle.verify_current(),writer.transaction() as c:
            from postgres_writer_consistency import acquire
            port=RecoverySwapPort(c);port.approval_store().lock();port.qev_repo.admission_lock();acquire(c)
            customer,person,job,warm,prepared,digest=_trial_prepared(c,cid,ct,knowledge,base=port)
            repo=ProviderAuditRepository(c,dialect="postgresql")
            if A.quota_wait_state(TASK):return (None,None,"provider_quota_wait"),trace
            if not A.provider_status().get("callable"):return (None,None,"provider_unavailable"),trace
            # Preserve original central cache semantics.
            if not EFF.can_attempt(c,cid,digest,task_name=YIELD_TASK,repository=repo):
                trace["reasons"]=["identical_source_rejected_by_central_gate"]
                return (None,None,"provider_copy_rejected_cached"),trace
            mode=ADAPTER.FLAGS.mode("first_touch",owner_user_id=customer["owner_user_id"],customer_id=cid)
            trace["three_layer_mode"]=mode
            ctx=signals=None
            if mode!="legacy":
                ctx,signals=prepare_first_touch(c,ContextPort(c,base=RecoverySwapPort(c)),cid,owner=customer["owner_user_id"],contact=ct,
                    as_of=prepared[0].get("as_of") or prepared[0].get("execution_at") or R.nowstr())
        scope=TrialScope(fixture,writer,{"customer_id":cid,"selected_contact_id":ct,"attempts":job["attempts"],"job":job,"copy_digest":digest},bundle,knowledge)
        def provider(payload):return _generate(scope,payload,copy_digest=digest,source_revision=bundle.revision)
        try:
            if mode=="legacy" or mode=="shadow":
                if ctx is not None:trace["three_layer_context_hash"]=ctx.context_hash
                proposal=provider(prepared[0])
            else:
                proposal=ADAPTER.generate_prepared(ctx,prepared[0],legacy_provider=provider,engagement=lambda:signals,trace=trace)
        except CachedRejection:
            trace["reasons"]=["identical_source_rejected_by_central_gate"]
            return (None,None,"provider_copy_rejected_cached"),trace
        except Exception as exc:
            with bundle.verify_current(),writer.transaction() as c:
                repo=ProviderAuditRepository(c,dialect="postgresql")
                already=bool(scope.replayed and _trial_yield_recorded(repo,cid,digest))
                result=COPY._copy_provider_failure(c,customer,digest,exc,trace,not already,
                    yield_repository=repo)
            return result,trace
        with bundle.verify_current(),writer.transaction() as c:
            base=RecoverySwapPort(c)
            base.approval_store().lock();base.qev_repo.admission_lock()
            from postgres_writer_consistency import acquire
            acquire(c)
            current=_trial_prepared(c,cid,ct,knowledge,base=base)
            if current[2]!=job or current[-1]!=digest:raise RuntimeError("trial_provider_context_changed")
            repo=ProviderAuditRepository(c,dialect="postgresql")
            already=bool(scope.replayed and _trial_yield_recorded(repo,cid,digest))
            result=COPY.review_copy_proposal(c,current[0],current[1],proposal,current[4],
                historical=current[3]["full_historical_relationship"],warm_context=current[3],
                trial_inquiry_mode=True,rejection_info=trace,copy_digest=digest,
                record_yield=not already,
                repository=ContextPort(c,base=base),yield_repository=repo)
        return result,trace
