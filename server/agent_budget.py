"""AG-09 server-owned budget policy and durable isolated attempt accounting."""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
from agent_contracts import Budget, digest, canonical
from provider_research_policy import WRITING_TASKS, PROCUREMENT_RESEARCH_TASKS
from provider_result_receipt import _write_atomic

VERSION="agent-budget-v1"

class BudgetError(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code

@dataclass(frozen=True)
class BudgetPolicy:
    """Explicit trusted limits; no change to current production settings."""
    remaining: Budget
    provider: Budget
    worker_deadline: datetime
    source_attempts: int
    max_total_tokens: int | None = None
    max_completion_tokens: int | None = None
    proposed_canary_caps: bool = True

    def __post_init__(self):
        if not isinstance(self.remaining,Budget) or not isinstance(self.provider,Budget):
            raise BudgetError("invalid_budget_policy")
        if self.worker_deadline.utcoffset() is None:
            raise BudgetError("invalid_worker_deadline")
        if type(self.source_attempts) is not int or self.source_attempts<0:
            raise BudgetError("invalid_source_budget")
        for n in (self.max_total_tokens,self.max_completion_tokens):
            if n is not None and (type(n) is not int or n<=0):
                raise BudgetError("invalid_token_budget")
        if self.max_total_tokens is not None and self.max_completion_tokens is None:
            raise BudgetError("completion_token_limit_required")

    def limits(self,request):
        caps=(Budget(4,6,3,4,120) if request.task_name in WRITING_TASKS
            else Budget(6,10,4,6,180) if request.task_name in PROCUREMENT_RESEARCH_TASKS
            else Budget(4,0,0,0,120))
        all_limits=[request.budget,self.remaining,self.provider]
        if self.proposed_canary_caps:all_limits.append(caps)
        values={k:min(getattr(b,k) for b in all_limits) for k in asdict(request.budget)}
        return Budget(**values)

    def binding(self,request):
        return digest([VERSION,asdict(self)|{"worker_deadline":self.worker_deadline.isoformat()},asdict(self.limits(request))])


class AttemptLedger:
    """Each actual HTTP attempt is reserved before GET; reservations never reset.
    Business admission/attempt mirror are injected idempotent trusted adapters.
    Production SQL/PG budget and lease authority are deliberately not assumed.
    """
    def __init__(self,folder,request,policy,*,business_admit,source_reserve):
        self.folder=Path(folder)
        self.request=request
        self.policy=policy
        self.business_admit=business_admit
        self.source_reserve=source_reserve
        if not callable(business_admit) or not callable(source_reserve):
            raise BudgetError("business_budget_adapter_required")
        self.path=self.folder/"attempt_ledger.data"
        self.lock_path=self.folder/"attempt_ledger.lock"
        self.binding=policy.binding(request)

    def _transaction(self,fn):
        fd=os.open(self.lock_path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"a+") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            if self.path.is_symlink():raise BudgetError("attempt_ledger_unsafe")
            if self.path.exists():
                try:
                    stored=json.loads(self.path.read_text(encoding="utf-8"))
                    data=stored["data"]
                    if stored["sha256"]!=digest(data) or data["binding"]!=self.binding:
                        raise ValueError
                except Exception:raise BudgetError("attempt_ledger_mismatch") from None
            else:
                data={"binding":self.binding,"business_admitted":False,"sources":{}}
            result=fn(data)
            _write_atomic(self.path,canonical({"data":data,"sha256":digest(data)}).encode("utf-8"))
            return result

    def admit(self):
        def op(data):
            # Callback must use parent logical ID as idempotency key and
            # recheck lease/owner/current business allowance on EVERY resume.
            if self.business_admit(self.request,self.request.logical_request_id,
                                   not data["business_admitted"]) is not True:
                raise BudgetError("business_admission_denied")
            data["business_admitted"]=True
        self._transaction(op)

    def reserve_source(self,receipt_id,url,hop,search_transport):
        # Tool receipt + endpoint fingerprint + redirect hop. No URL/query
        # content in the budget ledger. Repeated logical tool is not a new GET.
        if not re.fullmatch(r"[a-f0-9]{64}",receipt_id):
            raise BudgetError("invalid_source_receipt")
        key=digest([receipt_id,url,hop,bool(search_transport)])
        def op(data):
            if not data["business_admitted"]:raise BudgetError("business_admission_required")
            if key in data["sources"]:raise BudgetError("source_attempt_already_reserved")
            if len(data["sources"])>=self.policy.source_attempts:
                raise BudgetError("source_attempt_budget")
            # Mirror must reserve atomically/idempotently in existing business
            # ledger before network I/O. Refusal is a no-call result.
            info={"attempt_id":key,"tool_receipt_id":receipt_id,"url_hash":digest(url),
                  "hop":hop,"kind":"search" if search_transport else "page"}
            if self.source_reserve(self.request,info) is not True:
                raise BudgetError("source_admission_denied")
            data["sources"][key]=info
        self._transaction(op)
        return key

    def summary(self):
        return self._transaction(lambda data:{"business_admitted":data["business_admitted"],
            "source_attempts_reserved":len(data["sources"]),"source_attempt_limit":self.policy.source_attempts,
            "source_attempts_are_not_successes":True,"native_internal_calls":"unobservable"})


def token_allowance(policy,round_usage):
    """Reported token accounting; a missing usage report is not zero.
    max_completion_tokens is a provider output cap, not an exact input tokenizer.
    """
    if policy.max_total_tokens is None:return policy.max_completion_tokens
    totals=[]
    for u in round_usage:
        if not isinstance(u,dict) or type(u.get("total_tokens")) is not int:
            raise BudgetError("token_usage_unknown")
        totals.append(u["total_tokens"])
    left=policy.max_total_tokens-sum(totals)
    if left<=0:raise BudgetError("token_budget_exhausted")
    return min(left,policy.max_completion_tokens)
