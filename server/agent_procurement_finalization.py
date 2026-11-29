"""Isolated AG-13 procurement finalization after a received malformed final.

Not an automatic retry, production worker, or permission to send. Reopen
the original journal under its lock, recheck sources and the prior receipt,
and permit ONE independently authorized, no-tool direct-schema request.
Never pass the rejected model's ambiguous JSON to the new request.
"""
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from agent_contracts import AgentRequest, Mode, canonical, digest
from agent_provider_adapter import ProtocolError, strict_json, validate_value, received_usage, STRUCTURED_DIRECT
from agent_research_loop import SessionJournal, _bounded_call
from agent_session_receipt import SessionReceipts
from agent_security import private_spool_guard, scan
from agent_evidence import EvidenceLedger
from provider_result_receipt import _write_atomic
import lanjing_procurement_contact_research_service as P

VERSION="procurement-finalization-isolated-v1"
TASK="discover_procurement_contacts_v1"
MAX_INPUT=64_000
MAX_PAGES=12
MAX_OUTPUT_TOKENS=2500
ELIGIBLE_ERRORS=frozenset(("duplicate_json_key","schema_extra_fields"))

class FinalizationError(ValueError):pass

def _permit(authorize,request,kind,value):
    if authorize(request,kind,value) is not True:
        raise FinalizationError("finalization_authorization_denied")

def _normalized(value):
    return " ".join(str(value or "").split()).casefold()

def _literal_pair(quote,name,role):
    # Narrow literal adjacency for this diagnostic projection, not a
    # universal employment verifier or restriction on research discovery.
    sep=r"[\s,:;|—–\-()]+"
    return re.search(r"(?<!\w)(?:"+re.escape(name)+sep+re.escape(role)+
                     "|"+re.escape(role)+sep+re.escape(name)+r")(?!\w)",quote)

def _company(request):
    ctx=request.context
    f=ctx.get("research_frame")
    c=({"name":f.get("company_name"),"domain":f.get("official_domain"),"country":f.get("country")}
       if isinstance(f,dict) else ctx.get("company"))
    if not isinstance(c,dict) or not all(isinstance(c.get(k),str) and c[k].strip() for k in ("name","domain")):
        raise FinalizationError("company_binding_missing")
    return {k:c.get(k) for k in ("name","domain","country")}

def inspect_candidates(result,company,pages):
    """Conservative literal candidate projection, not employment/email proof.

    Only exact opened original passages and same bound company-domain pages
    qualify here. Even a literal direct address remains a candidate, never a
    verified or sendable mailbox. Shared/malformed/unsupported addresses do
    not destroy otherwise sourced names. No network, no role keyword gate.
    """
    candidates=[]; issues=[]
    for index,row in enumerate(result.get("contacts",[])):
        url=row["source_url"]; name=row["name"]; role=row["job_title"]
        quote=row["evidence_excerpt"]; mail=row["email"].strip().lower()
        text=pages.get(url)
        q=_normalized(quote);n=_normalized(name);r=_normalized(role)
        host=(urlsplit(url).hostname or "").lower()
        domain=company["domain"].lower().removeprefix("www.")
        pair=_literal_pair(q,n,r) if n and r else None
        if (not text or not domain or not (host==domain or host.endswith("."+domain))
            or not n or not r or not q or len(name.split())<2
            or q not in _normalized(text) or not pair):
            issues.append({"index":index,"reason":"person_role_original_not_bound"})
            continue
        candidate={"name":name,"job_title":role,"source_url":url,"evidence_excerpt":quote,
                   "email":None,"literal_mailbox_candidate":None,
                   "employment_status":"candidate_unverified",
                   "mailbox_association_status":"unverified","outbound_authorized":False}
        if mail:
            if not P.PWR.EMAIL_RE.fullmatch(mail) or P.BAD_LOCAL.match(mail.partition("@")[0]) or P.PURPOSE.is_shared_mailbox(mail):
                issues.append({"index":index,"reason":"shared_or_ineligible_mailbox_not_personal"})
            elif not re.match(r"[\s,:;|—–\-()]*"+re.escape(mail)+r"(?![\w@-]|\.[\w])",q[pair.end():]):
                issues.append({"index":index,"reason":"mailbox_not_in_person_role_quote"})
            else:
                # Co-occurrence is not ownership; never make it a sendable email.
                candidate["literal_mailbox_candidate"]=mail
        if not any(x["name"].casefold()==name.casefold() and x["job_title"].casefold()==role.casefold() for x in candidates):
            candidates.append(candidate)
    return {"candidates":candidates,"issues":issues,"business_result_admitted":False,
            "requires_independent_review":True,"outbound_authorized":False}

def _received_invalid_final(raw,request,reason):
    # Exactly one received outer response, matching model, final rather
    # than a tool request; duplicate keys or extra fields are eligible ONLY
    # as rejection reasons in the old inner answer, never in the new result.
    outer=strict_json(raw)
    if not isinstance(outer,dict) or outer.get("model")!=request.provider_route.model or outer.get("error"):
        raise FinalizationError("prior_identity_unverified")
    choices=outer.get("choices")
    if not isinstance(choices,list) or len(choices)!=1:
        raise FinalizationError("prior_not_final")
    c=choices[0];msg=c.get("message") or {}
    if c.get("finish_reason")!="stop" or msg.get("role")!="assistant" or msg.get("tool_calls") or msg.get("refusal"):
        raise FinalizationError("prior_not_final")
    inner=msg.get("content")
    if request.provider_route.protocol_version==STRUCTURED_DIRECT:
        # Duplicate keys in a direct envelope cannot safely establish the
        # action branch. Only an unambiguous, received final object with a
        # business-schema extra field may enter this independent child.
        obj=strict_json(inner)
        if (not isinstance(obj,dict) or set(obj)!={"action","tool_requests","final_result"}
            or obj["action"]!="final" or obj["tool_requests"]!=[]
            or not isinstance(obj["final_result"],dict)):
            raise FinalizationError("prior_not_final")
        try:validate_value(obj["final_result"],request.business_schema)
        except ProtocolError as exc:
            if exc.code==reason=="schema_extra_fields":return
        raise FinalizationError("prior_not_eligible_rejected_final")
    if request.provider_route.mode==Mode.STRUCTURED:
        obj=strict_json(inner)
        if not isinstance(obj,dict) or obj.get("action")!="final" or obj.get("tool_requests")!=[]:
            raise FinalizationError("prior_not_final")
        inner=obj.get("final_json")
    try:validate_value(strict_json(inner),request.business_schema)
    except ProtocolError as exc:
        if exc.code==reason and reason in ELIGIBLE_ERRORS:return
    raise FinalizationError("prior_not_eligible_rejected_final")

def finalize(root,request,*,authorize,admit,transport,deadline,isolated_test_enabled=False):
    """One distinct child receipt; caller must explicitly authorize scope and
    reserve an additional diagnostic attempt. No default live adapter.
    Expired original research remains terminal; this new step has its own
    short deadline and no new research budget. Never changes original journal.
    """
    if os.environ.get("CRM_TEST_MODE")!="1" or isolated_test_enabled is not True:
        raise FinalizationError("isolated_only")
    if (not isinstance(request,AgentRequest) or request.task_name!=TASK
        or not all(callable(x) for x in (authorize,admit,transport))
        or deadline.tzinfo is None or not 0<(deadline-datetime.now(timezone.utc)).total_seconds()<=120):
        raise FinalizationError("finalization_scope_invalid")
    company=_company(request)
    _permit(authorize,request,"finalization_session",{"logical_request_id":request.logical_request_id})
    with SessionJournal(root,request,private_guard=private_spool_guard) as j:
        last=j.last
        if not last or last["phase"]!="terminal" or last["data"]["status"]!="result_uncertain" or last["data"]["reason"] not in ELIGIBLE_ERRORS:
            raise FinalizationError("prior_not_eligible_rejected_final")
        state=last["data"]["state"]
        if "accounting" not in state:raise FinalizationError("prior_receipts_required")
        pending=next((e for e in reversed(j.events) if e["phase"]=="model_pending"),None)
        if not pending or pending["data"]["state"]["rounds"]!=state["rounds"]:
            raise FinalizationError("prior_receipt_missing")
        receipt=SessionReceipts(j.folder,request,authorize=authorize)
        def forbidden(_):raise FinalizationError("prior_replay_forbidden")
        item,_=receipt.execute("model",state["rounds"],0,pending["data"]["request"],forbidden,must_exist=True)
        if item["outcome"]!="received":raise FinalizationError("prior_receipt_not_received")
        _received_invalid_final(item["result"]["raw"],request,last["data"]["reason"])
        def recheck(rec):
            _permit(authorize,request,"finalization_source",rec)
        ledger=EvidenceLedger(j.folder,request,authorize=authorize,source_recheck=recheck)
        pages={}
        for eid,rec in sorted(state["sources"].items()):
            if rec["source_type"] not in ("public_original","official_original") or rec["source_url"]!=rec["final_url"] or rec.get("conflicts"):continue
            obj=ledger.read(eid,expected=rec)
            if obj.get("raw_base64") is not None:pages[rec["source_url"]]=obj["text"]
        if not pages or len(pages)>MAX_PAGES:raise FinalizationError("originals_required")
        inp={"company":company,"opened_originals":[{"url":u,"text":t} for u,t in sorted(pages.items())]}
        scan(inp)
        prompt=("Use only these already opened originals. Return the direct business schema with unique keys. "
                "Cite the literal person and role in the same original excerpt. Retain a named lead with an empty email "
                "if no independently associated personal mailbox is shown. Shared sales/general mailboxes are "
                "background, not people or personal addresses. Do not claim independent verification, send or use tools.")
        body={"model":request.provider_route.model,"messages":[{"role":"system","content":prompt},
                {"role":"user","content":canonical(inp)}],"stream":False,"max_tokens":MAX_OUTPUT_TOKENS,
                "response_format":{"type":"json_schema","json_schema":{"name":"business_result","strict":True,"schema":request.business_schema}}}
        if len(canonical(body).encode())>MAX_INPUT:raise FinalizationError("finalization_input_capacity")
        # Reuse stable child receipt binding, but use a distinct directory
        # and fixed slot. It cannot reopen the original inference.
        folder=j.folder/"finalization"
        folder.mkdir(mode=0o700,exist_ok=True)
        child=SessionReceipts(folder,request,authorize=authorize)
        binding={"version":VERSION,"prior_terminal_hash":digest(last),"prior_receipt":item["receipt_id"],
                 "request":body}
        _permit(authorize,request,"finalization_request",binding)
        def operation(key):
            _permit(authorize,request,"finalization_request",binding)
            if admit(request,key,binding) is not True:raise FinalizationError("additional_attempt_denied")
            remain=(deadline-datetime.now(timezone.utc)).total_seconds()
            return {"raw":_bounded_call(lambda:transport(body),remain)}
        received,reused=child.execute("model",1,0,binding,operation)
        if received["outcome"]!="received":raise FinalizationError("finalization_not_received")
        raw=received["result"]["raw"]
        _permit(authorize,request,"finalization_response",{"receipt_id":received["receipt_id"],"response_hash":digest(raw)})
        report={"prior_status":"result_uncertain","prior_reason":last["data"]["reason"],
                "prior_receipt_id":item["receipt_id"],"receipt_id":received["receipt_id"],"reused":reused,
                "usage":received_usage(raw,request.provider_route),"actual_cost":None,
                "production_admission":False,"business_result_admitted":False}
        try:
            outer=strict_json(raw); c=outer["choices"]
            if outer.get("model")!=request.provider_route.model or outer.get("error") or len(c)!=1:
                raise FinalizationError("finalization_identity")
            msg=c[0]["message"]
            if c[0]["finish_reason"]!="stop" or msg.get("role")!="assistant" or msg.get("tool_calls") or msg.get("refusal"):
                raise FinalizationError("finalization_not_final")
            value=validate_value(strict_json(msg["content"]),request.business_schema)
            scan(value)
            projection=inspect_candidates(value,company,pages)
            report.update(status="needs_review",contract_valid=True,**projection)
        except (ProtocolError,FinalizationError,ValueError,KeyError,TypeError) as exc:
            report.update(status="result_uncertain",contract_valid=False,reason=getattr(exc,"code","invalid_finalization"),candidates=[])
        _permit(authorize,request,"finalization_result",report)
        _write_atomic(folder/"report.json",canonical(report).encode())
        return report
