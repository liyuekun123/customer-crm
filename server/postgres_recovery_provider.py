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
    if not A.provider_enabled():raise A.ProviderPausedError("Provider paused")
    path,cached,_=RECEIPTS.reserve(base,key,schema={"type":"object"},max_bytes=A.CODEX_MAX_OUTPUT,allow_new=True)
    if cached is not None:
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
