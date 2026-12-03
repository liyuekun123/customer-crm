"""AG-11 read-only metadata projection of trusted isolated runtime journals.

No prompts, excerpts, tool arguments, raw responses, credentials, or private
URLs enter the projection. Publication happens in the worker, not the UI.
The real production audit store/retention and authorization adapter remain
explicit deployment prerequisites.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
import os
import stat
import re
import json
from collections import Counter
from urllib.parse import urlsplit

from agent_contracts import digest, canonical, TASK_TOOLS, Status
from agent_evidence import STATUSES, SCOPES
from provider_result_receipt import _write_atomic

VERSION="agent-runtime-audit-v1"
MAX_BYTES=1_000_000
MAX_EVENTS=300
MAX_DAY_ROWS=5000
ZONE=ZoneInfo("Asia/Shanghai")
HASH=re.compile(r"[a-f0-9]{64}")
ID=re.compile(r"[A-Za-z0-9_.:-]{1,100}")
MODELS=re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}")
COUNTERS=("model_receipts_received","model_receipts_no_call","model_receipts_uncertain",
          "tool_receipts_received","tool_receipts_uncertain","source_attempts_reserved",
          "source_attempt_limit","provider_tokens_reported")
STATUSES_SAFE=frozenset(s.value for s in Status)
PHASES=frozenset(("checkpoint","model_pending","model_received","tool_pending","tool_completed","terminal"))
REASONS=frozenset(("timeout","model_timeout","tool_timeout","quota_refused","rate_limit","preflight",
    "unsupported","refused","no_progress","deadline_or_time_budget","model_round_budget","tool_budget",
    "tool_call_budget","search_budget","page_budget","conversation_budget","source_attempt_budget",
    "source_admission_denied","authorization_denied","authorization_unavailable","tool_not_authorized",
    "query_not_authorized","url_not_authorized","model_outcome_unknown","tool_outcome_unknown",
    "child_outcome_uncertain","interrupted_without_receipt","interrupted_pending_phase",
    "session_binding_changed","session_outcome_unknown","model_refusal","token_usage_unknown",
    "token_budget_exceeded_reported","final","completed","schema_invalid","invalid_tool_arguments",
    "invalid_arguments","original_missing","evidence_access_denied","original_integrity_mismatch",
    "unknown_tool","tool_denied","data_scope_denied","grant_changed","public_query_denied",
    "public_url_denied","public_private_data_denied","sensitive_content","sensitive_field",
    "role_boundary","source_deadline_expired","tool_result_not_authorized","tool_result_too_large",
    "tool_not_authorized","source_budget_exhausted","result_uncertain","evidence_capacity"))


def _count(value):
    return value if type(value) is int and 0<=value<=10**12 else None


def _reason(value):
    if value is None:return None
    return value if isinstance(value,str) and value in REASONS else "other_reason"


def _id(value):
    if value is None:return None
    return value if isinstance(value,str) and ID.fullmatch(value) else digest(value)


def _hash(value):
    return value if isinstance(value,str) and HASH.fullmatch(value) else None


def _model(value):
    return value if isinstance(value,str) and MODELS.fullmatch(value) and not re.search(r"(?i)(?:sk-|ghp_|bearer|password|secret|token)",value) else "unknown"


def _time(value):
    stamp=datetime.fromisoformat(value)
    if stamp.tzinfo is None:raise ValueError("audit timestamp must include offset")
    return stamp.astimezone(ZONE).isoformat(timespec="seconds")


def _duration(value):
    return round(value*1000) if type(value) in (int,float) and 0<=value<=86400 else None


def _domain(url):
    if not isinstance(url,str):return None
    try:
        p=urlsplit(url)
        if p.scheme!="https" or p.username or p.password or p.query or p.fragment:return None
        return p.hostname if p.hostname and re.fullmatch(r"[a-z0-9.-]{1,253}",p.hostname) else None
    except ValueError:return None


def _usage(usage):
    if not isinstance(usage,dict):return None
    return {k:_count(usage.get(k)) for k in ("prompt_tokens","completion_tokens","total_tokens")}


def _source(record):
    kind=record.get("source_type")
    if kind not in ("official_original","public_original","search_hint","legacy_history","seller_catalogue",
       "approved_spec","bound_correspondence","owner_attested_card","verified_internal_official_excerpt",
       "contact_reference","skill_reference","internal_reference"):kind="other"
    return {"evidence_id":_hash(record.get("evidence_id")),"source_type":kind,
        "tool":record.get("tool_name") if record.get("tool_name") in ALL_TOOLS else "unknown",
        "tool_call_hash":digest(record.get("tool_call_id")),
        "domain":_domain(record.get("final_url") or record.get("source_url")),
        "url_hash":digest(record["source_url"]) if record.get("source_url") else None,
        "content_sha256":_hash(record.get("content_sha256")),
        "original_opened":record.get("original_kind")=="web_original_bytes",
        "identity_conflict":bool(record.get("conflicts")),
        "bound_official":record.get("verification_status")=="bound_official_original"}


ALL_TOOLS=frozenset().union(*TASK_TOOLS.values())


def project(request,events,*,denials=0,purpose="isolated_test"):
    """Full ordered metadata from checked journal, never trust model citations."""
    if purpose not in ("isolated_test","engineering_probe"):raise ValueError("audit purpose")
    if not events or len(events)>MAX_EVENTS:raise ValueError("audit events capacity")
    last=events[-1];state=last["data"]["state"]
    trace=[];started={};tool_names={}
    for e in events:
        phase=e["phase"]
        if phase not in PHASES:raise ValueError("audit phase")
        d=e["data"];s=d["state"];round_no=s["rounds"]
        elapsed=_duration(s.get("elapsed"))
        row={"seq":e["seq"],"at":_time(e["at"]),"phase":phase,"round":round_no,
             "elapsed_ms":elapsed}
        if phase=="model_pending":
            started[("model",round_no)]=elapsed
            row["request_hash"]=_hash(d.get("request_hash"))
            row["receipt_id"]=_hash(d.get("receipt_id"))
        elif phase=="model_received":
            start=started.get(("model",round_no))
            row.update(response_hash=_hash(d.get("response_hash")),receipt_id=_hash(d.get("receipt_id")),
                execution_source="receipt_reuse" if d.get("receipt_reused") else "mock_response_received",
                provider_reported_usage=_usage(s["usage"][-1] if s["usage"] else None),
                duration_ms=max(0,elapsed-start) if start is not None and elapsed is not None else None)
        elif phase=="tool_pending":
            call=d["call"];cid=digest(call["call_id"]);name=call["name"]
            name=name if name in request.allowed_tools else "unknown"
            tool_names[cid]=name
            started[("tool",cid)]=elapsed
            row.update(tool=name,call_hash=cid,arguments_hash=digest(call["arguments"]),tool_key=_hash(d.get("key")))
        elif phase=="tool_completed":
            result=d["result"];cid=digest(result["call_id"]);value=result.get("data") or {}
            start=started.get(("tool",cid))
            row.update(tool=tool_names.get(cid,"unknown"),call_hash=cid,receipt_id=_hash(d.get("receipt_id")),
                execution_source=d.get("execution_source") if d.get("execution_source") in ("receipt_reuse","loop_cache","tool_execution") else "unknown",
                outcome=result["status"] if result.get("status") in ("ok","error") else "unknown",
                error_code=_reason(result.get("error_code")),
                result_kind=value.get("status") if value.get("status") in ("hits","empty","off_topic","unavailable","ok") else None,
                evidence_ids=[x for x in value.get("session_evidence_ids",[]) if _hash(x)],
                duration_ms=max(0,elapsed-start) if start is not None and elapsed is not None else None)
        elif phase=="terminal":
            row.update(status=d["status"] if d["status"] in STATUSES_SAFE else "unknown",reason=_reason(d.get("reason")))
        trace.append(row)
    sources=[_source(v) for v in state["sources"].values()]
    claims=[{"claim_id":_hash(c.get("claim_id")),"scope":c.get("scope") if c.get("scope") in SCOPES else "other",
        "support_status":c.get("support_status") if c.get("support_status") in STATUSES else "unknown",
        "evidence_ids":[x for x in c.get("evidence_ids",[]) if _hash(x)],
        "confidence_is_model_report":c.get("model_confidence") is not None}
        for c in state["claims"].values()]
    accounting=state.get("accounting") or {}
    tools={r["call_hash"]:r for r in trace if r["phase"]=="tool_completed"}
    success=sum(r["outcome"]=="ok" for r in tools.values())
    cached=sum(r["execution_source"] in ("loop_cache","receipt_reuse") for r in tools.values())
    summary={"model_rounds":_count(state["rounds"]),"tool_requests":_count(state["tool_requests"]),
        "tool_executions":_count(state["tool_executions"]),"tool_completed_unique":len(tools),
        "tool_ok":success,"tool_cache_reuse":cached,"opened_originals":sum(s["original_opened"] for s in sources),
        "bound_official_originals":sum(s["bound_official"] for s in sources),
        "unopened_hints":sum(s["source_type"]=="search_hint" for s in sources),
        "claims_reviewed":len(claims),"claims_confirmed":sum(c["support_status"]=="confirmed_fact" for c in claims),
        "claims_supported_inference":sum(c["support_status"]=="supported_inference" for c in claims),
        "authorization_denials":_count(denials),"elapsed_ms":_duration(state["elapsed"]),
        "actual_cost":None,"actual_paid_calls":None,"business_applied":None,"draft_conversion":None,
        **{k:_count(accounting.get(k)) for k in COUNTERS},
        "provider_token_usage_complete":accounting.get("provider_token_usage_complete") is True}
    return {"version":VERSION,"id":request.logical_request_id,"task":request.task_name,
        "task_id":_id(request.task_id),"owner":_id(request.owner_user_id),
        "target_id":_id(request.customer_id or request.prospect_id),
        "model":_model(request.provider_route.model),"route_mode":request.provider_route.mode.value,
        "protocol":_id(request.provider_route.protocol_version),"evidence_kind":"mock",
        "purpose":purpose,"started_at":_time(events[0]["at"]),"updated_at":_time(last["at"]),
        "status":last["data"]["status"] if last["phase"]=="terminal" else "incomplete",
        "terminal_reason":_reason(last["data"].get("reason")),"summary":summary,
        "trace":trace,"sources":sources,"claims":claims,
        "budget":{k:_count(v) for k,v in (accounting.get("effective_agent_budget") or {}).items()
                  if k in ("model_rounds","tool_calls","search_calls","page_reads","seconds")},
        "limitations":["isolated_mock_not_billable_evidence","no_business_yield_attestation",
                       "source_attempts_are_reservations","unknown_is_not_zero"]}


class AuditStore:
    """Explicit, test-only metadata directory; read APIs never open journals."""
    def __init__(self,root):
        if os.environ.get("CRM_TEST_MODE")!="1":raise PermissionError("isolated audit only")
        self.root=Path(root)
        self._root_ok()

    def _root_ok(self):
        if not self.root.exists() and not self.root.is_symlink():return False
        info=self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:
            raise PermissionError("audit root unavailable")
        return True

    def publish(self,request,events,*,denials=0,purpose="isolated_test"):
        row=project(request,events,denials=denials,purpose=purpose)
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self._root_ok()
        target=self.root/(row["id"]+".json")
        if target.is_symlink():raise PermissionError("audit target unavailable")
        raw=canonical({"row":row,"sha256":digest(row)}).encode("utf-8")
        if len(raw)>MAX_BYTES:raise ValueError("audit capacity")
        _write_atomic(target,raw)
        return row

    def _load(self,path):
        if not self._root_ok():raise LookupError("audit unavailable")
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077 or info.st_nlink!=1 or info.st_size>MAX_BYTES:
            raise LookupError("audit unavailable")
        data=json.loads(path.read_text("utf-8"))
        row=data["row"]
        if data["sha256"]!=digest(row) or row["version"]!=VERSION or path.name!=row["id"]+".json":
            raise LookupError("audit integrity")
        return row

    @staticmethod
    def _authorized(row,uid,*,admin=False,authorize=None):
        # Employee requires CURRENT trusted authorization, not historical owner.
        if admin and uid=="usr_alex":return True
        return row["owner"]==uid and callable(authorize) and authorize(uid,row["id"],row["target_id"]) is True

    @staticmethod
    def _visible(row,now):
        day=now.astimezone(ZONE).date()
        return day-timedelta(days=6)<=datetime.fromisoformat(row["started_at"]).date()<=day

    def detail(self,uid,key,*,admin=False,authorize=None,now=None):
        if not HASH.fullmatch(key):raise ValueError("audit id")
        try:row=self._load(self.root/(key+".json"))
        except (OSError,ValueError,KeyError,TypeError):raise LookupError("audit unavailable") from None
        if not self._visible(row,now or datetime.now(timezone.utc)) or not self._authorized(row,uid,admin=admin,authorize=authorize):
            raise LookupError("audit unavailable")
        return row

    def list_day(self,uid,day,*,admin=False,authorize=None,now=None,limit=25,offset=0):
        # Bounded metadata list only; aggregate analysis is a separate worker operation.
        if not self._root_ok():return [],0,False
        rows=[];scanned=0;partial=False
        for path in self.root.glob("*.json"):
            scanned+=1
            if scanned>MAX_DAY_ROWS:partial=True;break
            try:row=self._load(path)
            except (OSError,LookupError,ValueError,KeyError,TypeError):continue
            if row["started_at"][:10]!=day or not self._visible(row,now or datetime.now(timezone.utc)):continue
            if not self._authorized(row,uid,admin=admin,authorize=authorize):continue
            rows.append({k:row[k] for k in ("id","task","task_id","target_id","owner","model","route_mode","purpose","started_at","status","summary","terminal_reason")})
        rows.sort(key=lambda r:(r["started_at"],r["id"]),reverse=True)
        return rows[offset:offset+limit],len(rows),partial


def aggregate(rows):
    """Offline worker calculation by task/model/day/mode/purpose. Never mix probes with yield."""
    groups={}
    for r in rows:
        key=(r["started_at"][:10],r["task"],r["model"],r["route_mode"],r["purpose"])
        groups.setdefault(key,{})[r["id"]]=r
    out=[]
    def ratio(n,d):return n/d if d else None
    def percentile(values,p):
        values=sorted(values)
        return values[max(0,(len(values)*p+99)//100-1)] if values else None
    for key,byid in sorted(groups.items()):
        all_rows=list(byid.values())
        terminal=[r for r in all_rows if r["status"]!="incomplete"]
        completed=[r for r in terminal if r["status"]=="completed"]
        def total(field,items=terminal):
            values=[r["summary"].get(field) for r in items]
            return sum(values) if values and all(type(v) is int for v in values) else None
        def rate(n,d):return ratio(n,d) if n is not None and d is not None else None
        durations=[r["summary"]["elapsed_ms"] for r in terminal if type(r["summary"]["elapsed_ms"]) is int]
        counts=total("model_receipts_received",completed)
        out.append({"day":key[0],"task":key[1],"model":key[2],"mode":key[3],"purpose":key[4],
            "sessions":len(all_rows),"terminal":len(terminal),"completed":len(completed),
            "unknown_outcomes":sum(r["status"]=="result_uncertain" for r in terminal),
            "originals":total("opened_originals"),"source_attempts":total("source_attempts_reserved"),
            "original_per_attempt":rate(total("opened_originals"),total("source_attempts_reserved")),
            "tool_success_rate":rate(total("tool_ok"),total("tool_completed_unique")),
            "cache_rate":rate(total("tool_cache_reuse"),total("tool_completed_unique")),
            "confirmed_claim_rate":rate(total("claims_confirmed"),total("claims_reviewed")),
            "model_receipts_per_completed":rate(counts,len(completed)),
            "provider_tokens_reported":total("provider_tokens_reported"),
            "tokens_complete_sessions":sum(r["summary"]["provider_token_usage_complete"] for r in terminal),
            "authorization_denials":total("authorization_denials"),
            "p50_ms":percentile(durations,50),"p95_ms":percentile(durations,95),
            "latency_sample_count":len(durations),"actual_cost":None,"actual_paid_calls":None,
            "real_research_to_draft":None,"business_yield":None,
            "denominators":{"tool_success_and_cache":"unique_completed_tool_calls","claims":"reviewed_claims",
                "latency":"terminal_sessions_with_elapsed","source":"reserved_network_attempts",
                "calls":"completed_sessions_with_child_receipts"}})
    return out


def legacy_activity(routing,provider_mode):
    """Only persisted server observation fields; never use model's research object."""
    routing=routing if isinstance(routing,dict) else {}
    mode=routing.get("research_mode")
    if mode not in ("native_tools","crm_supplied_evidence"):mode="unknown"
    raw=routing.get("observed_research_activity")
    raw=raw if isinstance(raw,dict) else {}
    # Old rows with no observed event counts must remain unknown.
    fields=("web_calls","local_commands","opened_originals","source_attempts")
    return {"mode":mode,"provider_mode":provider_mode if provider_mode in ("codex","http","antigravity") else "unknown",
        "observation_status":raw.get("status") if raw.get("status") in ("recorded","unavailable","completed","partial","empty") else "unknown",
        **{k:_count(raw.get(k)) for k in fields},
        "actual_cost":None,"actual_paid_calls":None,
        "native_internal_calls":"unobservable","model_citations_are_not_tool_events":True}


def safe_legacy_activity(activity):
    activity=activity if isinstance(activity,dict) else {}
    return {**{k:_count(activity.get(k)) for k in ("web_calls","local_commands","opened_originals","source_attempts")},
        "status":activity.get("status") if activity.get("status") in ("recorded","unavailable","completed","partial","empty") else "unknown"}
