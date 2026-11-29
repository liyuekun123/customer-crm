"""AG-09 exact child receipts. Reuse legacy reserve/commit/uncertain.

Only a trusted caller supplies route admission/transport. No HTTP, production
lease, billing or business write in this module.
"""
from dataclasses import asdict
from contextlib import nullcontext, contextmanager
import json
import os
from pathlib import Path
import re
from agent_contracts import digest, canonical
from agent_provider_adapter import TransportFailure
import provider_result_receipt as RECEIPTS
import provider_efficiency_guard as EFFICIENCY

VERSION="agent-child-receipt-v1"
MAX_BYTES=2_000_000
SCHEMA={"type":"object","required":["receipt_id","binding","outcome","result"],
        "additionalProperties":False,"properties":{
        "receipt_id":{"type":"string"},"binding":{"type":"string"},
        "outcome":{"type":"string","enum":["received","preflight_no_call","definitive_quota_no_call"]},
        "result":{"type":"object"}}}

class ReceiptError(RuntimeError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code


def fallback_safe(outcome,*,any_progress=False):
    # No ambiguity-based retry. The original priority chain must independently
    # attest no inference/tool progress before using this decision.
    return not any_progress and outcome in ("preflight_no_call","definitive_quota_no_call")

def legacy_circuit_admission(settings_for_route):
    """Reuse existing circuit and priority admission; caller chooses scope.

    No setting path is inferred from model input. Recovery outcome updates
    remain the responsibility of the existing trusted Provider adapter.
    """
    @contextmanager
    def admit(request,receipt_id):
        path=settings_for_route(request.provider_route)
        with EFFICIENCY.admission(path):
            state=EFFICIENCY.circuit_state(path)
            if not EFFICIENCY.recovery_allows(state,request.task_name):
                raise EFFICIENCY.QuotaAdmissionPaused("Provider circuit or priority paused; no call")
            yield
    return admit


class SessionReceipts:
    """Stable per-round slots prevent changing payload/route to replay a call."""
    def __init__(self,folder,request,*,authorize,admission=None):
        self.folder=Path(folder)/"child_receipts"
        self.folder.mkdir(mode=0o700,exist_ok=True)
        if self.folder.is_symlink():raise ReceiptError("unsafe_receipt_store")
        os.chmod(self.folder,0o700)
        self.request=request
        self.authorize=authorize
        self.admission=admission or (lambda _request,_key:nullcontext())
        self.binding=digest([VERSION,request.logical_request_id,request.input_snapshot_hash,
                             request.owner_user_id,asdict(request.provider_route),request.schema_version,
                             request.prompt_version,request.policy_version])

    def key(self,kind,round_no,ordinal,payload):
        if kind not in ("model","tool") or type(round_no) is not int or round_no<1 or type(ordinal) is not int or ordinal<0:
            raise ReceiptError("invalid_child_slot")
        return digest([self.binding,kind,round_no,ordinal,digest(payload)])

    def _slot(self,kind,round_no,ordinal,key):
        path=self.folder/f"{kind}-{round_no:03}-{ordinal:03}.slot"
        if path.is_symlink():raise ReceiptError("unsafe_receipt_store")
        if path.exists():
            if path.read_text(encoding="ascii")!=key:raise ReceiptError("child_binding_changed")
        else:
            RECEIPTS._write_atomic(path,key.encode("ascii"))

    def execute(self,kind,round_no,ordinal,payload,operation,*,must_exist=False):
        key=self.key(kind,round_no,ordinal,payload)
        if self.authorize(self.request,"receipt_access",{"receipt_id":key,"kind":kind}) is not True:
            raise ReceiptError("receipt_authorization_denied")
        slot=self.folder/f"{kind}-{round_no:03}-{ordinal:03}.slot"
        if must_exist and not slot.exists():
            raise ReceiptError("interrupted_without_receipt")
        self._slot(kind,round_no,ordinal,key)
        path=self.folder/key
        # Never let the legacy quota-refused archive/retry behavior open a
        # second attempt for this exact slot. Terminal no-call is a receipt.
        if path.exists():
            try:
                if path.is_symlink() or (path/"state.json").is_symlink():
                    raise ValueError
                meta=RECEIPTS._read_json(path/"state.json")
                if meta.get("status")=="quota_refused":
                    raise ReceiptError("legacy_refusal_requires_explicit_route_decision")
                if meta.get("status")!="completed":
                    raise ReceiptError("child_outcome_uncertain")
                if (path/"receipt.json").is_symlink():raise ValueError
            except ReceiptError:raise
            except Exception:raise ReceiptError("child_outcome_uncertain") from None
        elif must_exist:
            raise ReceiptError("interrupted_without_receipt")
        try:
            path,cached,label=RECEIPTS.reserve(self.folder,key,schema=SCHEMA,max_bytes=MAX_BYTES)
        except (RECEIPTS.DuplicatePending,RECEIPTS.OutcomeUncertain):
            raise ReceiptError("child_outcome_uncertain") from None
        if cached is not None:
            if cached["binding"]!=self.binding or cached["receipt_id"]!=key:
                raise ReceiptError("child_receipt_mismatch")
            return cached,True
        # Model admission uses the same efficiency/circuit boundary when
        # supplied by the trusted route adapter. Never retry on admission error.
        try:
            with self.admission(self.request,key) if kind=="model" else nullcontext():
                value=operation(key)
                if not isinstance(value,dict):raise ReceiptError("invalid_child_result")
                item={"receipt_id":key,"binding":self.binding,"outcome":"received","result":value}
        except EFFICIENCY.QuotaAdmissionPaused:
            item={"receipt_id":key,"binding":self.binding,"outcome":"preflight_no_call","result":{"kind":"preflight"}}
        except TransportFailure as exc:
            # A classification alone cannot certify zero usage. Only preflight
            # and definitive upstream refusal from trusted transport are safe.
            if kind=="model" and exc.kind in ("preflight","quota_refused"):
                item={"receipt_id":key,"binding":self.binding,
                      "outcome":"preflight_no_call" if exc.kind=="preflight" else "definitive_quota_no_call",
                      "result":{"kind":exc.kind}}
            else:
                RECEIPTS.uncertain(path,exc.kind)
                raise
        except BaseException:
            RECEIPTS.uncertain(path,"operation_interrupted")
            raise
        try:
            RECEIPTS._validate(item,SCHEMA)
            if len(RECEIPTS._json_bytes(item))>MAX_BYTES:raise ValueError
            RECEIPTS.commit(path,item,kind="agent_child")
        except Exception:
            RECEIPTS.uncertain(path,"receipt_commit_failed")
            raise ReceiptError("child_outcome_uncertain") from None
        return item,False

    def summary(self):
        """Count child receipts, not replayed logical rounds or token guesses."""
        result={"model_receipts_received":0,"model_receipts_no_call":0,
                "model_receipts_uncertain":0,"tool_receipts_received":0,
                "tool_receipts_uncertain":0}
        for slot in self.folder.glob("*.slot"):
            kind=slot.name.split("-",1)[0]
            if kind not in ("model","tool"):continue
            state="uncertain"
            try:
                if slot.is_symlink():raise ValueError
                key=slot.read_text(encoding="ascii")
                if not re.fullmatch(r"[a-f0-9]{64}",key):raise ValueError
                path=self.folder/key
                if path.is_symlink() or (path/"state.json").is_symlink() or (path/"receipt.json").is_symlink():
                    raise ValueError
                meta=RECEIPTS._read_json(path/"state.json")
                if meta.get("status")=="completed":
                    raw=(path/"receipt.json").read_bytes()
                    import hashlib
                    if hashlib.sha256(raw).hexdigest()!=meta.get("receipt_sha256"):raise ValueError
                    receipt=RECEIPTS._validate(json.loads(raw),SCHEMA)
                    if receipt["binding"]!=self.binding or receipt["receipt_id"]!=key:raise ValueError
                    state="received" if receipt["outcome"]=="received" else "no_call"
            except Exception:pass
            label=f"{kind}_receipts_{state}"
            if label in result:result[label]+=1
        return result


class ApplicationReceipt:
    """Separate result receipt and application marker, never applies CRM itself.

    Caller must hold the parent session lock and use its existing transactional
    business idempotency key. An interrupted apply is unknown, never replayed.
    """
    def __init__(self,folder,request):
        self.path=Path(folder)/"business_application.data"
        self.logical_id=request.logical_request_id

    def _read(self):
        if self.path.is_symlink():raise ReceiptError("application_store_unsafe")
        if not self.path.exists():return None
        try:
            stored=json.loads(self.path.read_text())
            value=stored["data"]
            if stored["sha256"]!=digest(value) or value["logical_id"]!=self.logical_id:raise ValueError
            return value
        except Exception:raise ReceiptError("application_outcome_uncertain") from None

    def _write(self,value):
        RECEIPTS._write_atomic(self.path,canonical({"data":value,"sha256":digest(value)}).encode())

    def received(self,result):
        value={"logical_id":self.logical_id,"result_hash":digest(result),"status":"received_not_applied"}
        old=self._read()
        if old:
            if old["result_hash"]!=value["result_hash"]:raise ReceiptError("application_result_mismatch")
            return old
        self._write(value)
        return value

    def begin(self,result):
        old=self.received(result)
        if old["status"]=="applied":return False
        if old["status"]!="received_not_applied":raise ReceiptError("application_outcome_uncertain")
        self._write(dict(old,status="application_pending"))
        return True

    def applied(self,result,transaction_ref):
        old=self._read()
        if not old or old["status"]!="application_pending" or old["result_hash"]!=digest(result) or not transaction_ref:
            raise ReceiptError("application_binding_mismatch")
        self._write(dict(old,status="applied",transaction_ref=transaction_ref))
