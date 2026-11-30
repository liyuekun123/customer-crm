"""Original procurement Provider route on private synthetic transport only.

One running research attempt binds to one exact public input. The receipt is
independent of the research result transaction; an unknown outcome is never
replayed. Completed output is advisory, not a verified contact.
"""
import hashlib
import json
import os
import fcntl
from postgres_recovery_provider import Fixture, Scope
from postgres_provider_scope import _SCOPE,current
from postgres_provider_audit import audit_scope,ROLE as AUDIT_ROLE
import provider_result_receipt as RECEIPTS
import account_limit_config as LIMIT

TASK="discover_procurement_contacts_v1"

def receipt_path(fixture,cid,attempt,stamp):
    if type(fixture) is not Fixture or os.environ.get("CRM_TEST_MODE")!="1":
        raise PermissionError("Private procurement Provider required")
    key=hashlib.sha256(json.dumps([cid,attempt,stamp],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return fixture.root/"procurement_provider_claim_receipts"/key

def _digest(payload):
    return hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

class ProcurementScope(Scope):
    def __init__(self,fixture,session,customer,original_name,attempt,stamp):
        self.fixture=fixture
        self.session=session
        self.customer=customer
        self.original_name=original_name
        self.attempt=attempt
        self.stamp=stamp
        self.context=None
        self.responses=[]

    def check(self):
        super().check()
        import agent_research_entrypoints as AGENT
        if AGENT.active_plan(TASK) is not None:
            raise PermissionError("Private procurement Provider cannot use another Agent plan")
        if self.fixture.audit_pool.role!=AUDIT_ROLE or self.fixture.audit_pool.root!=self.fixture.root:
            raise PermissionError("Wrong Provider audit pool")
        if LIMIT.PROCUREMENT_OWNER.get()!=self.customer.get("owner_user_id"):
            raise PermissionError("Procurement budget owner mismatch")

    def recipient(self,task,context):
        import lanjing_procurement_contact_research_service as PCR
        self.check()
        customer=self.customer
        public=context.get("public_company") or {}
        if (task!=TASK or context.get("customer_id")!=customer["id"]
            or public.get("name")!=customer["name"] or public.get("domain")!=customer["domain"]
            or public.get("country")!=customer.get("country")):
            raise PermissionError("Procurement Provider context mismatch")
        with self.session.transaction(read_only=True) as c:
            from postgres_qev_gate import ProcurementAdmissionEvidence
            ProcurementAdmissionEvidence(c)
            row=c.execute("SELECT name,domain,country,owner_user_id,excluded,merged_into FROM customers WHERE id=%s",(customer["id"],)).fetchone()
            expected=(self.original_name,customer["domain"],customer.get("country"),customer.get("owner_user_id"),customer.get("excluded"))
            if not row or tuple(row[:5])!=expected or row[5]:
                raise RuntimeError("Procurement Provider customer changed")
            record=c.execute("SELECT status,version,attempt_count,updated_at FROM crm_procurement_research WHERE customer_id=%s",(customer["id"],)).fetchone()
            if not record or tuple(record)!=("running",PCR.VERSION,self.attempt,self.stamp):
                raise RuntimeError("Procurement Provider claim changed")
        self.context=context

    def mock(self,route,payload):
        # Original routing can fallback on a proven quota refusal; every
        # actual transport rechecks identity and current running attempt.
        import httpx
        if self.context is None:raise PermissionError("Procurement context not checked")
        self.recipient(TASK,self.context)
        with httpx.Client(transport=self.fixture.transport,trust_env=False) as client:
            response=client.post("https://fixture.invalid/"+route,json=payload)
            self.responses.append(response.status_code)
            return response

    def receipt_path(self):
        return receipt_path(self.fixture,self.customer["id"],self.attempt,self.stamp)

def _verify(fixture,receipt,cid,owner,*,expected_digest=None):
    if expected_digest is not None and receipt.get("input_hash")!=expected_digest:
        raise RuntimeError("Procurement receipt input mismatch")
    result=receipt["result"]
    audit=result.get("_provider_audit") or {}
    if not audit.get("synthetic_fixture") or not audit.get("audit_persisted") or not audit.get("result_receipt_id"):
        raise RuntimeError("Procurement receipt not audited")
    with audit_scope(fixture.audit_pool):
        with fixture.audit_pool.transaction(read_only=True) as c:
            row=c.execute("SELECT task_name,customer_id,status,receipt_source,receipt_id,skill_routing_json FROM provider_call_audit WHERE id=%s",(audit.get("audit_id"),)).fetchone()
            if not row or tuple(row[:5])!=(TASK,cid,"completed","synthetic_fixture",audit["result_receipt_id"]):
                raise RuntimeError("Procurement receipt audit mismatch")
            if (json.loads(row[5] or "{}") or {}).get("procurement_budget_owner")!=owner:
                raise RuntimeError("Procurement receipt owner mismatch")
    return result

def inspect_completed(fixture,cid,owner,attempt,stamp):
    """Read-only verification for an interrupted business transaction."""
    path=receipt_path(fixture,cid,attempt,stamp)
    state=RECEIPTS._read_json(path/"state.json")
    raw=(path/"receipt.json").read_bytes()
    if (state.get("status")!="completed" or state.get("key")!=path.name
        or hashlib.sha256(raw).hexdigest()!=state.get("receipt_sha256")):
        raise RuntimeError("Procurement receipt unverified")
    return _verify(fixture,json.loads(raw),cid,owner,expected_digest=path.with_name(path.name+".input").read_text())

def generate(fixture,session,customer,original_name,attempt,stamp,payload):
    import email_ai_provider as A
    if type(fixture) is not Fixture or current() is not None:
        raise PermissionError("Explicit isolated procurement Provider required")
    scope=ProcurementScope(fixture,session,customer,original_name,attempt,stamp)
    path=scope.receipt_path()
    digest=_digest(payload)
    try:
        scope.recipient(TASK,payload)
        path.parent.mkdir(mode=0o700,exist_ok=True)
        with open(path.parent/("."+path.name+".binding-lock"),"a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            binding=path.with_name(path.name+".input")
            if not binding.exists():RECEIPTS._write_atomic(binding,digest.encode())
            if binding.read_text()!=digest:raise RuntimeError("Procurement Provider input changed")
        path,cached,_=RECEIPTS.reserve(path.parent,path.name,schema={"type":"object"},max_bytes=A.CODEX_MAX_OUTPUT)
        if cached is not None:
            result=_verify(fixture,cached,customer["id"],customer.get("owner_user_id"),expected_digest=digest)
            _,routes=A._priority_routes(TASK)
            if (result.get("_provider_audit") or {}).get("provider_profile_id") not in {r[0] for r in routes}:
                raise RuntimeError("Procurement receipt route changed")
            return result
    except Exception as exc:
        raise A.ProviderResultUncertain("Procurement attempt requires receipt reconciliation") from exc
    mark=_SCOPE.set(scope)
    try:
        with audit_scope(fixture.audit_pool):
            result=A.discover_procurement_contacts(payload)
            receipt={"input_hash":digest,"result":result}
            _verify(fixture,receipt,customer["id"],customer.get("owner_user_id"),expected_digest=digest)
            RECEIPTS.commit(path,receipt)
        return result
    except A.ProviderQuotaError as exc:
        if exc.fallback_safe and all(status==429 for status in scope.responses):
            RECEIPTS.quota_refused(path,"procurement_definitive_quota_or_no_call")
            raise
        RECEIPTS.uncertain(path,"procurement_provider_unsettled")
        raise A.ProviderResultUncertain("Procurement quota outcome uncertain") from exc
    except Exception as exc:
        RECEIPTS.uncertain(path,"procurement_provider_unsettled")
        raise A.ProviderResultUncertain("Procurement Provider result requires reconciliation") from exc
    finally:_SCOPE.reset(mark)


def save_checkpoint(fixture,customer,original_name,attempt,stamp,result,manual,budget,context):
    """Persist already independently checked research result before CRM commit."""
    cid=customer["id"]
    owner=customer.get("owner_user_id")
    proof=inspect_completed(fixture,cid,owner,attempt,stamp)
    path=receipt_path(fixture,cid,attempt,stamp)
    state=RECEIPTS._read_json(path/"state.json")
    data={"customer":customer,"original_name":original_name,"attempt":attempt,"stamp":stamp,
        "result":result,"manual":manual,"budget":budget,"context":context,
        "audit_id":proof["_provider_audit"]["audit_id"],"receipt_sha256":state["receipt_sha256"]}
    encoded=RECEIPTS._json_bytes(data)
    envelope={"data":data,"sha256":hashlib.sha256(encoded).hexdigest()}
    file=path/"research_checkpoint.json"
    if file.exists():
        if RECEIPTS._read_json(file)!=envelope:raise RuntimeError("Procurement checkpoint changed")
    else:RECEIPTS._write_atomic(file,RECEIPTS._json_bytes(envelope))


def load_checkpoint(fixture,cid,owner,attempt,stamp):
    """Return a verified complete business result, or None if not preserved.

    Never recover from only an AI reply: the original independent source
    verification must already have completed and been checkpointed.
    """
    path=receipt_path(fixture,cid,attempt,stamp)
    file=path/"research_checkpoint.json"
    if not file.is_file():return None
    envelope=RECEIPTS._read_json(file)
    data=envelope["data"]
    if (hashlib.sha256(RECEIPTS._json_bytes(data)).hexdigest()!=envelope.get("sha256")
        or data["customer"]["id"]!=cid or data["customer"].get("owner_user_id")!=owner
        or data["attempt"]!=attempt or data["stamp"]!=stamp
        or data["result"].get("ai_fallback_status")!="completed"):
        raise RuntimeError("Procurement checkpoint unverified")
    proof=inspect_completed(fixture,cid,owner,attempt,stamp)
    state=RECEIPTS._read_json(path/"state.json")
    if (data["audit_id"]!=proof["_provider_audit"]["audit_id"]
        or data["receipt_sha256"]!=state["receipt_sha256"]):
        raise RuntimeError("Procurement checkpoint receipt changed")
    return data
