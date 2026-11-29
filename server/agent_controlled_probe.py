"""Controlled synthetic protocol probe. No CRM context or automatic rollout.

The operator must supply a current, independently verified spending bound or
explicit owner approval of unpriced, count-limited synthetic testing, and an
authorization/reservation callback. No production caller is wired.
The ledger reserves the attempt BEFORE the POST, including its worst-case
amount if known. It never refunds an uncertain attempt and cannot prove what
a vendor actually charged.
"""
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
import fcntl
import json
import os
import re
import secrets
import urllib.request
import urllib.error
from urllib.parse import urlsplit

import provider_profiles as PROFILES
from provider_result_receipt import _write_atomic
from agent_contracts import Capability, ToolResult, canonical, digest
from agent_provider_adapter import (ECHO, FINAL, MAX_RESPONSE, PROTOCOLS, ProtocolAdapter,
    ProtocolError, TransportFailure, bind_route, strict_json, _usage)
from agent_security import private_spool_guard

VERSION="ag13-synthetic-probe-v1"
PROMPT=("Synthetic protocol probe: first call echo_token for slots a and b in one response, "
        "then after receiving both results call slot c in a second response, then return "
        "the three returned tokens in slot order in the final JSON. Do not guess tokens.")
MAX_REQUEST_BYTES=24000
MAX_OUTPUT_TOKENS=512
MAX_CALLS=9

def observed_metadata(raw):
    """Keep only bounded response metadata, never vendor text or credentials."""
    result={"reported_model":None,"usage":None,"finish_reason":None,"tool_calls":None}
    try:
        d=strict_json(raw)
        if not isinstance(d,dict):return result
        model=d.get("model")
        if isinstance(model,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}",model) and not re.search(r"(?i)(sk-|ghp_|bearer|password|secret|token)",model):
            result["reported_model"]=model
        result["usage"]=_usage(d.get("usage"))
        choices=d.get("choices")
        if isinstance(choices,list) and len(choices)==1 and isinstance(choices[0],dict):
            choice=choices[0];reason=choice.get("finish_reason")
            if reason in ("stop","tool_calls","length","content_filter","function_call"):
                result["finish_reason"]=reason
            msg=choice.get("message")
            if isinstance(msg,dict) and isinstance(msg.get("tool_calls"),list):
                result["tool_calls"]=len(msg["tool_calls"])
    except (ProtocolError,TypeError,ValueError):pass
    return result

@dataclass(frozen=True)
class Approval:
    approval_id:str
    profile_id:str
    model:str
    endpoint_fingerprint:str
    protocols:tuple
    expires_at:str
    currency:str
    max_cost_minor:int|None
    per_call_bound_minor:int|None
    max_calls:int
    purpose:str="synthetic_probe_only"
    owner_approved_unpriced:bool=False
    diagnostic_reported_model:str|None=None

    def validate(self):
        priced=(type(self.max_cost_minor) is int and self.max_cost_minor>0
                and type(self.per_call_bound_minor) is int and self.per_call_bound_minor>0
                and type(self.max_calls) is int
                and self.max_calls*self.per_call_bound_minor<=self.max_cost_minor)
        unpriced=(self.owner_approved_unpriced is True and self.max_cost_minor is None
                  and self.per_call_bound_minor is None)
        if (not re.fullmatch(r"[a-f0-9]{64}",self.approval_id)
                or not re.fullmatch(r"[a-f0-9]{64}",self.endpoint_fingerprint)
                or self.purpose!="synthetic_probe_only"
                or self.currency not in ("USD","CNY")
                or type(self.max_calls) is not int or not 1<=self.max_calls<=MAX_CALLS
                or not (priced or unpriced)
                or (self.diagnostic_reported_model is not None and (
                    not isinstance(self.diagnostic_reported_model,str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}",self.diagnostic_reported_model)
                    or re.search(r"(?i)(sk-|ghp_|bearer|password|secret|token)",self.diagnostic_reported_model)
                    or self.diagnostic_reported_model==self.model
                    or not self.owner_approved_unpriced))
                or not self.protocols or len(set(self.protocols))!=len(self.protocols)
                or any(p not in PROTOCOLS for p in self.protocols)):
            raise PermissionError("probe_approval_invalid")
        expiry=datetime.fromisoformat(self.expires_at)
        if expiry.tzinfo is None or expiry<=datetime.now(timezone.utc):
            raise PermissionError("probe_approval_expired")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def _post(profile,body):
    # Existing validated public DNS and pinned TLS; no proxy, redirects or retry.
    try:
        url=PROFILES.validate_url(profile["base_url"])
        addresses=PROFILES.check_public_host(url)
        host=urlsplit(url).hostname
        key=profile["api_key"]
        if not isinstance(key,str) or not key or any(c in key for c in "\r\n"):
            raise ValueError
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),
            PROFILES.PinnedHTTPSHandler(host,addresses[0]))
        req=urllib.request.Request(url+"/chat/completions",data=body,method="POST",
            headers={"Content-Type":"application/json","Accept":"application/json",
                     "Authorization":"Bearer "+key})
    except (ValueError,KeyError,IndexError,OSError):
        raise TransportFailure("preflight") from None
    try:
        with opener.open(req,timeout=30) as response:
            raw=response.read(MAX_RESPONSE+1)
        if len(raw)>MAX_RESPONSE:raise TransportFailure("uncertain")
        text=raw.decode("utf-8")
        if key in text:raise TransportFailure("uncertain")
        return text
    except urllib.error.HTTPError as exc:
        # A status alone never proves no billing, or unsupported tools.
        exc.close()
        raise TransportFailure("rate_limit" if exc.code==429 else "uncertain") from None
    except TimeoutError:
        raise TransportFailure("timeout") from None
    except (OSError,ValueError,UnicodeError):
        raise TransportFailure("uncertain") from None


def run_probe(root,approval,protocol,*,load_profile,authorize_and_reserve):
    """Only fixed challenge messages. No caller-supplied prompts or tools.

    Trusted callback must verify current authorization, external-transfer scope
    and independently established cost bound (including provider fees), or
    explicit owner approval of unpriced count-limited testing, and reserve the
    unique request ID. A local counter is not a vendor spending cap.
    No default callback exists.
    """
    if not isinstance(approval,Approval) or not callable(authorize_and_reserve):
        raise PermissionError("explicit_probe_approval_required")
    approval.validate()
    if protocol not in approval.protocols:raise PermissionError("protocol_not_approved")
    def bound_profile():
        profile=load_profile(approval.profile_id)
        route=bind_route(profile["id"],profile["model"],profile["base_url"],protocol)
        if (route.profile_id,route.model,route.endpoint_fingerprint)!=(approval.profile_id,approval.model,approval.endpoint_fingerprint):
            raise PermissionError("approved_route_changed")
        return profile,route
    _,route=bound_profile()
    root=Path(root)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    private_spool_guard(root,approval.approval_id)
    folder=root/approval.approval_id
    folder.mkdir(mode=0o700,exist_ok=True)
    private_spool_guard(root,approval.approval_id)
    fd=os.open(folder/"lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        private_spool_guard(root,approval.approval_id)
        path=folder/"ledger.json"
        binding=digest([VERSION,asdict(approval)])
        if path.exists():
            stored=json.loads(path.read_text("utf-8"))
            ledger=stored["ledger"]
            if stored["sha256"]!=digest(ledger) or ledger["binding"]!=binding:
                raise PermissionError("approval_binding_changed")
        else:ledger={"binding":binding,"protocols":{},"attempts":[]}
        def save():_write_atomic(path,canonical({"ledger":ledger,"sha256":digest(ledger)}).encode())
        if protocol in ledger["protocols"]:raise PermissionError("probe_already_started")
        if any(x.get("status")=="started" for x in ledger["protocols"].values()):
            raise PermissionError("unsettled_probe_protocol")
        if any(a["status"] in ("reserved","uncertain") for a in ledger["attempts"]):
            raise PermissionError("unsettled_probe_attempt")
        ledger["protocols"][protocol]={"status":"started"}
        save()
        # Only a named diagnostic experiment can decode the observed alias.
        # The wire request always uses the configured model. Never change
        # production ProtocolAdapter identity checks or certify vendor identity.
        from dataclasses import replace
        decoder_route=replace(route,model=approval.diagnostic_reported_model) if approval.diagnostic_reported_model else route
        adapter=ProtocolAdapter(decoder_route,[ECHO],FINAL)
        tokens={k:secrets.token_hex(16) for k in "abc"}
        messages=[{"role":"user","content":PROMPT}]
        result={"protocol":protocol,"model":route.model,"route_hash":digest(asdict(route)),
            "evidence_kind":"transport_test" if os.environ.get("CRM_TEST_MODE")=="1" else "synthetic_provider_probe",
            "capability":"unknown","reason":"incomplete","tool_count":0,"request_count":0,
            "usage":[],"observations":[],"actual_cost":None,"production_admission":False,
            "diagnostic_reported_model":approval.diagnostic_reported_model,
            "independent_model_identity_verified":False}
        pending=None
        try:
            for index in range(3):
                approval.validate()
                profile,_=bound_profile()
                body=adapter.payload(messages)
                body["model"]=route.model
                body["max_tokens"]=MAX_OUTPUT_TOKENS
                raw=canonical(body).encode("utf-8")
                if len(raw)>MAX_REQUEST_BYTES:raise ProtocolError("probe_payload_too_large")
                if len(ledger["attempts"])>=approval.max_calls:raise PermissionError("probe_budget_exhausted")
                rid=digest([binding,protocol,index,digest(body)])
                reservation={"id":rid,"protocol":protocol,"round":index+1,
                             "request_hash":digest(body),"cost_bound_minor":approval.per_call_bound_minor,
                             "status":"reserved"}
                if authorize_and_reserve(approval,route,reservation.copy()) is not True:
                    raise PermissionError("probe_spending_not_authorized")
                ledger["attempts"].append(reservation);pending=reservation;save()
                result["request_count"]+=1
                response=_post(profile,raw)
                # Persist response digest before decode; never persist raw vendor body.
                observation=observed_metadata(response)
                result["observations"].append(observation)
                pending.update(status="response_received",response_hash=digest(response),observation=observation)
                save();pending=None
                turn=adapter.decode(response)
                result["usage"].append(turn.usage)
                if index==2:
                    if turn.calls or turn.final!={"tokens":[tokens[k] for k in "abc"]}:
                        raise ProtocolError("challenge_not_proven")
                    result.update(capability="unknown" if approval.diagnostic_reported_model else "supported",
                        reason="alias_diagnostic_challenge_passed" if approval.diagnostic_reported_model else "challenge_passed")
                    break
                expected=("a","b") if index==0 else ("c",)
                slots=tuple(c.arguments["slot"] for c in turn.calls)
                if len(slots)!=len(expected) or set(slots)!=set(expected):
                    raise ProtocolError("probe_tool_sequence_mismatch")
                result["tool_count"]+=len(slots)
                messages=adapter.append_results(messages,turn,[ToolResult(c.call_id,"ok",
                    {"token":tokens[c.arguments["slot"]]}) for c in turn.calls])
        except (ProtocolError,TransportFailure,PermissionError) as exc:
            reason=exc.code if isinstance(exc,ProtocolError) else exc.kind if isinstance(exc,TransportFailure) else "authorization_or_budget_denied"
            if pending:
                pending["status"]="preflight_no_call" if reason=="preflight" else "uncertain"
                save()
            result.update(capability="degraded" if result["request_count"] else "unknown",reason=reason)
        except Exception:
            if pending:
                pending["status"]="uncertain";save()
            result.update(capability="degraded",reason="probe_outcome_unknown")
        result["usage"] += [None]*(result["request_count"]-len(result["usage"]))
        result["reserved_cost_minor"]=(None if approval.owner_approved_unpriced
            else sum(a["cost_bound_minor"] for a in ledger["attempts"]))
        result["currency"]=approval.currency
        ledger["protocols"][protocol]=result
        save()
        return result
