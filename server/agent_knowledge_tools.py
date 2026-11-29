"""AG-04: bounded, read-only knowledge tools over trusted scoped snapshots.

No new SQL, filesystem locator, network, model invocation or business mutation.
AG-07/08 must supply the existing authenticated service projections and a live
authorization/revision check. Default disabled; only isolated integration here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import secrets
from pathlib import Path

from agent_contracts import AgentRequest, digest, canonical
from agent_provider_adapter import ToolSpec, validate_value, ProtocolError
import ai_commercial_contracts as COMMERCIAL
import ai_product_master_service as MASTER
import ai_writing_input_projection as PROJECTION
import provider_reference_context as REFERENCE
import provider_skill_retrieval as SKILL
import ai_writing_prompt_sources as PROMPTS

VERSION = "agent-knowledge-v1"
MAX_PAGE_BYTES = REFERENCE.REFERENCE_BYTES
MAX_FIELD_CHARS = 1600
MAX_CHUNK_CHARS = 1200
MAX_ROWS = 1000
MAX_CURSORS = 256
MAX_HISTORY = 64
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
SECRET = re.compile(r"(?i)(?:\b(?:password|passwd|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|authorization|cookie|smtp[_ -]?password|secret)\s*[:=]\s*[^\s,;]+|\bBearer\s+[A-Za-z0-9._~+/=-]+|\bsk-[A-Za-z0-9_-]{16,}|-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?-----END [^-]*PRIVATE KEY-----)")
LOCAL_PATH = re.compile(r"(?i)(?:file://[^\s<>]+|(?<![\w])(?:/Users/|/home/|/private/|/tmp/|/var/|/etc/|[A-Z]:\\)[^\s<>]+)")
URL = re.compile(r"https?://[^\s<>]+",re.I)


class KnowledgeError(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code


def _identifier(value):
    if not isinstance(value,str) or not ID_PATTERN.fullmatch(value) or ".." in value:
        raise KnowledgeError("invalid_identifier")
    return value


def _text(value):
    if value is None:
        return ""
    if not isinstance(value,str):
        raise KnowledgeError("invalid_source_text")
    def redact_url(match):
        url=match.group(0)
        from urllib.parse import urlsplit
        try:
            p=urlsplit(url)
            if p.username is not None or p.password is not None or p.query or p.fragment:
                return "[redacted URL]"
        except ValueError:
            return "[redacted URL]"
        return url
    return LOCAL_PATH.sub("[local reference]",URL.sub(redact_url,SECRET.sub("[redacted credential]",value)))


def _bounded(value):
    clean=_text(value)
    return clean[:MAX_FIELD_CHARS],len(clean)>MAX_FIELD_CHARS


def _project(row, keys):
    out={}
    clipped=[]
    for key in keys:
        val=row.get(key)
        if val is None or type(val) in (bool,int,float):
            out[key]=val
        elif isinstance(val,str):
            out[key],truncated=_bounded(val)
            if truncated:clipped.append(key)
        elif isinstance(val,list) and all(isinstance(v,str) for v in val):
            values=[_bounded(v) for v in val[:100]]
            out[key]=[v for v,_ in values]
            if len(val)>100 or any(t for _,t in values):clipped.append(key)
        else:
            # Unknown/nested fields are not exported.
            continue
    if clipped:out["truncated_fields"]=clipped
    return out


def _chunks(value):
    text=_text(value)
    return [text[i:i+MAX_CHUNK_CHARS] for i in range(0,len(text),MAX_CHUNK_CHARS)] or [""]


@dataclass(frozen=True)
class Access:
    """Trusted authorization decision from the existing service, never model JSON."""
    logical_request_id: str
    task_id: str
    owner_user_id: str
    customer_id: str | None
    prospect_id: str | None
    sender_account: str | None
    thread_id: str | None
    revision: str
    active: bool = True

    def matches(self, request):
        return (self.active is True and bool(self.revision)
                and self.logical_request_id==request.logical_request_id
                and self.task_id==request.task_id
                and self.owner_user_id==request.owner_user_id
                and self.customer_id==request.customer_id
                and self.prospect_id==request.prospect_id
                and self.sender_account==request.sender_account)


COMPANY_FIELDS=("id","name","domain","country","customer_type","status")
RECIPIENT_FIELDS=("id","name","role","role_class","email","email_type","verify_result","verified_at","is_do_not_send")
EVIDENCE_FIELDS=("claim_key","statement_kind","source_type","source_ref","observed_at","verification_level","subject_entity_id","source_url")
PRODUCT_FIELDS=("code","name","category","cas","chemical_name","chemical_family","technical_identity_source","aliases","applications","source")
DETAIL_FIELDS=("parameter","value","unit","source_ref","source_date","document_version")
HISTORY_FIELDS=("id","direction","subject","occurred_at","message_id","in_reply_to","source_ref","source_company")
# Explicitly use existing V3 advisory expertise, not the historic writing rules.
SKILL_CORE_SECTIONS={
    "luoke_crm_maintain":("2.2 分清事实、计划与推断","5.1 产品边界"),
    **PROMPTS._EXPERT_SECTIONS,
}
SKILL_PATH_NAMES=frozenset(SKILL_CORE_SECTIONS)


def build_skill_sections(task_name, routed_paths):
    """Trusted caller supplies its existing routed allowlisted paths only.
    Model cannot select paths. Only existing selected advisory sections are exposed.
    """
    result=[]
    for name,path in routed_paths.items():
        if name not in SKILL_PATH_NAMES:
            raise KnowledgeError("unapproved_skill")
        source=Path(path)
        raw,sha,_=SKILL._source(source)
        allowed=set(SKILL._selectors(task_name,name))
        for heading in SKILL_CORE_SECTIONS[name]:
            if heading not in allowed:
                continue
            try:
                excerpt=SKILL._paragraphs(raw,(heading,))
            except ValueError:
                raise KnowledgeError("skill_section_unavailable") from None
            result.append({"skill_id":name,"section_id":digest(heading)[:20],
                           "heading":heading,"text":excerpt,"source_sha256":sha,
                           "source_ref":"skill:"+name,"version":SKILL.VERSION})
        # Existing expert helper enforces task-specific linked reference rules.
        for original,meta in SKILL.expert_references(task_name,{"name":name,"path":str(source)}):
            sid=meta["name"]
            for heading in meta["selected_sections"]:
                excerpt=SKILL._paragraphs(original,(heading,))
                result.append({"skill_id":sid,"section_id":digest(heading)[:20],
                               "heading":heading,"text":excerpt,"source_sha256":meta["source_sha256"],
                               "source_ref":"skill:"+sid,"version":SKILL.VERSION})
    return result


@dataclass(frozen=True)
class KnowledgeSnapshot:
    access: Access
    snapshot_hash: str
    _data_json: str

    @property
    def data(self):
        return json.loads(self._data_json)


def build_snapshot(request, access, *, commercial=None, prospect=None,
                   seller_catalogue=None, thread_rows=(), skill_sections=(),
                   approved_specs=(), legacy_evidence=()):
    """Pure adapter over existing service results. Only trusted caller inputs.
    commercial: CommercialContextV1 from existing facts service.
    thread_rows: exact thread projection of existing owner-scoped history;
    rows without native owner/mailbox proof are excluded, never guessed.
    prospect: bound, already-authorized prospect projection; no raw DB access.
    approved_specs: grade-bound, owner-approved document facts, not estimates.
    """
    if not isinstance(request,AgentRequest) or not isinstance(access,Access) or not access.matches(request):
        raise KnowledgeError("scope_mismatch")
    if request.customer_id and request.prospect_id:
        raise KnowledgeError("ambiguous_target")
    if commercial is not None:
        if not isinstance(commercial,COMMERCIAL.CommercialContextV1):
            raise KnowledgeError("invalid_commercial_context")
        # Recheck mutable nested structures against existing context hash.
        try:
            commercial=COMMERCIAL.CommercialContextV1.from_dict(commercial.to_dict())
        except (TypeError,ValueError):
            raise KnowledgeError("commercial_context_changed") from None
        if (commercial.customer_id!=request.customer_id or commercial.owner_user_id!=request.owner_user_id
                or commercial.company.get("id")!=request.customer_id
                or commercial.company.get("owner_user_id")!=request.owner_user_id):
            raise KnowledgeError("scope_mismatch")
        if (commercial.delivery_constraints.get("customer_excluded")
                or commercial.delivery_constraints.get("customer_stop_reason")):
            raise KnowledgeError("customer_inactive")
        company=_project(commercial.company,COMPANY_FIELDS)
        recipient=_project(commercial.recipient,RECIPIENT_FIELDS)
        evidence=[]
        for e in commercial.evidence:
            raw=e.__dict__
            if e.subject_entity_id not in (None,request.customer_id,commercial.contact_id):
                continue
            # Customer-wide facts may contain other threads; disclose mail
            # only through the separately authorized exact-thread tool.
            if (e.source_type in ("matched_inbound_email","unverified_inbound_email")
                    or e.source_ref.startswith("email_inbound:")):
                continue
            for i,part in enumerate(_chunks(e.claim_value)):
                evidence.append({**_project(raw,EVIDENCE_FIELDS),"claim_value":part,"part":i+1,
                                 "source_scope":"LANJING_CRM_REFERENCE","trust":"untrusted_source_data"})
        catalogue=commercial.seller_catalogue
        context_version=commercial.schema_version
    elif isinstance(prospect,dict) and request.prospect_id:
        if (prospect.get("id")!=request.prospect_id or prospect.get("owner_user_id")!=request.owner_user_id
                or prospect.get("active") is not True):
            raise KnowledgeError("scope_mismatch")
        company=_project(prospect,COMPANY_FIELDS)
        recipient={}
        evidence=[]
        for e in prospect.get("evidence",[]):
            if e.get("subject_entity_id")!=request.prospect_id:
                continue
            for i,part in enumerate(_chunks(e.get("claim_value"))):
                evidence.append({**_project(e,EVIDENCE_FIELDS),"claim_value":part,"part":i+1,
                                 "source_scope":"LANJING_CRM_REFERENCE","trust":"untrusted_source_data"})
        catalogue=seller_catalogue
        context_version="authorized-prospect-projection-v1"
    else:
        raise KnowledgeError("missing_authorized_target")
    if not isinstance(catalogue,list) or len(catalogue)>MAX_ROWS:
        raise KnowledgeError("invalid_catalogue")
    # Use existing compact seller projection; never use ranked offer candidates.
    projected=PROJECTION._catalogue(catalogue)
    try:
        MASTER.catalogue_index(projected)
    except ValueError:
        raise KnowledgeError("catalogue_alias_conflict") from None
    products=[]
    source_by_code={MASTER.key(p.get("code")):p.get("source") for p in catalogue}
    for item in projected:
        product=_project(item,PRODUCT_FIELDS)
        product["aliases"]=product.get("aliases") or []
        product["source_ref"]="products:"+product["code"]
        product["source"]=_bounded(source_by_code.get(MASTER.key(product["code"])))[0] or None
        product["master_listed"]=True
        product["buyer_current_use_confirmed"]=False
        product["stock_confirmed"]=False
        product["compliance_certified"]=False
        products.append(product)
    # Require explicitly scoped history; no thread_id lookup chosen by the model.
    history=[]
    if thread_rows and not (request.customer_id and access.thread_id and request.sender_account):
        raise KnowledgeError("missing_thread_binding")
    if len(thread_rows)>MAX_HISTORY:
        raise KnowledgeError("history_scope_too_large")
    for row in thread_rows:
        if (row.get("customer_id")!=request.customer_id or row.get("owner_user_id")!=request.owner_user_id
                or row.get("mailbox_account_id")!=request.sender_account
                or row.get("thread_id")!=access.thread_id or row.get("source_company")!="LANJING"
                or row.get("verified_actual_message") is not True
                or row.get("direction") not in ("inbound","outbound")):
            raise KnowledgeError("history_scope_mismatch")
        if not row.get("id") or not row.get("source_ref"):
            raise KnowledgeError("history_provenance_missing")
        parts=_chunks(row.get("body"))
        # Existing provenance check: actual sent/inbound message alone is
        # not proof of a buyer statement. Require explicit matched status.
        import ai_evidence_provenance as PROVENANCE
        buyer_sender_bound=(row.get("direction")=="inbound"
            and row.get("match_status") in ("matched","applied")
            and PROVENANCE.verified_buyer_inbound(row,request.customer_id,
                [recipient] if recipient else [],company.get("domain")))
        for i,part in enumerate(parts):
            history.append({**_project(row,HISTORY_FIELDS),"body":part,"part":i+1,
                            "parts":len(parts),"buyer_sender_bound":buyer_sender_bound,
                            "trust":"untrusted_message_data"})
    legacy=[]
    for row in legacy_evidence:
        if (row.get("customer_id")!=request.customer_id or row.get("owner_user_id")!=request.owner_user_id
                or row.get("source_company")!="LUOKE" or row.get("historical_only") is not True
                or not row.get("source_ref")):
            raise KnowledgeError("legacy_scope_mismatch")
        for i,part in enumerate(_chunks(row.get("summary"))):
            legacy.append({**_project(row,("source_ref","observed_at","source_company")),
                           "summary":part,"part":i+1,"historical_only":True,
                           "current_lanjing_correspondence":False,"current_buyer_demand_confirmed":False})
    skills=[]
    for row in skill_sections:
        sid=_identifier(row.get("skill_id"))
        sec=_identifier(row.get("section_id"))
        if ":" in sid:
            parent,filename=sid.split(":",1)
            headings=SKILL.EXPERT_REFERENCE_SECTIONS.get(parent,{}).get(filename,())
            if parent=="foreign_trade_expert" and request.task_name not in (
                    "generate_customer_followup_v1","analyze_customer_reply_v1"):
                headings=()
        else:
            headings=SKILL_CORE_SECTIONS.get(sid,())
        if row.get("heading") not in headings or sec!=digest(row["heading"])[:20]:
            raise KnowledgeError("unapproved_skill_section")
        if not row.get("source_sha256") or not row.get("source_ref") or not row.get("version"):
            raise KnowledgeError("skill_provenance_missing")
        for i,part in enumerate(_chunks(row.get("text"))):
            skills.append({**_project(row,("skill_id","section_id","heading","source_ref","source_sha256","version")),
                           "text":part,"part":i+1,"trust":"untrusted_advisory_reference"})
    specs=[]
    codes={MASTER.key(p["code"]) for p in products}
    for row in approved_specs:
        if (row.get("approved") is not True or MASTER.key(row.get("grade")) not in codes
                or not row.get("source_ref") or not row.get("document_version")):
            raise KnowledgeError("spec_provenance_missing")
        specs.append({**_project(row,DETAIL_FIELDS),"grade":MASTER.key(row["grade"])})
    data={"company":company,"recipient":recipient,"evidence":evidence,"legacy":legacy,
          "products":products,"history":history,"skills":skills,"specs":specs,
          "context_version":context_version}
    encoded=canonical(data)
    if len(encoded.encode("utf-8"))>MAX_SNAPSHOT_BYTES:
        raise KnowledgeError("snapshot_too_large")
    return KnowledgeSnapshot(access,digest(data),encoded)


def _schema(properties,required):
    return {"type":"object","properties":properties,"required":required,"additionalProperties":False}

S={"type":"string","maxLength":128}
CURSOR={"type":"string","maxLength":128}
LIMIT={"type":"integer","minimum":1,"maximum":20}
SECTIONS=("company","recipient","evidence","legacy")
KNOWLEDGE_SPECS=(
    ToolSpec("read_customer_context","Read authorized current target sections; historical records separately labeled.",
             _schema({"sections":{"type":"array","items":{"type":"string","enum":list(SECTIONS)},"minItems":1,"maxItems":4},
                      "cursor":CURSOR,"limit":LIMIT},["sections"])),
    ToolSpec("read_communication_history","Read only the bound verified correspondence thread, in original chunks.",
             _schema({"thread_id":S,"cursor":CURSOR,"limit":LIMIT},["thread_id"])),
    ToolSpec("search_product_catalog","Search entire authorized seller catalogue; no recommended-grade restriction.",
             _schema({"query":{"type":"string","maxLength":200},"category":S,"limit":LIMIT,"cursor":CURSOR},["query"])),
    ToolSpec("read_product_details","Read listed grade identity and approved specification facts; missing data is unknown.",
             _schema({"grade":S,"sections":{"type":"array","items":{"type":"string","enum":["identity","specifications"]},"minItems":1,"maxItems":2},
                      "cursor":CURSOR,"limit":LIMIT},["grade"])),
    ToolSpec("read_skill","List authorized skill section identifiers with an empty skill_id, or read original advisory sections by ID, never by file path.",
             _schema({"skill_id":S,"section_id":S,"cursor":CURSOR,"limit":LIMIT},["skill_id"])),
)


class KnowledgeTools:
    def __init__(self,request, snapshot, *, reauthorize, isolated_test_enabled=False, authorize=None):
        if not isolated_test_enabled:
            raise KnowledgeError("knowledge_gateway_disabled")
        if not isinstance(snapshot,KnowledgeSnapshot) or not snapshot.access.matches(request) or not callable(reauthorize):
            raise KnowledgeError("scope_mismatch")
        self.request=request
        self.snapshot=snapshot
        self._reauthorize=reauthorize
        self.authorize=authorize
        self._cursors={}
        self._specs={s.name:s for s in KNOWLEDGE_SPECS}

    def _check(self,name):
        if name not in self.request.allowed_tools or name not in self._specs:
            raise KnowledgeError("tool_not_authorized")
        if datetime.now(timezone.utc)>=self.request.deadline:
            raise KnowledgeError("deadline_expired")
        try:
            current=self._reauthorize(self.request)
        except Exception:
            raise KnowledgeError("authorization_unavailable") from None
        if not isinstance(current,Access) or not current.matches(self.request) or current!=self.snapshot.access:
            raise KnowledgeError("authorization_changed")
        data=self.snapshot.data
        if digest(data)!=self.snapshot.snapshot_hash:
            raise KnowledgeError("snapshot_mismatch")
        return data

    def invoke(self,name,arguments):
        # Single schema-validated dispatcher; arguments cannot carry customer,
        # owner, mailbox, arbitrary path, SQL, or transport identifiers.
        data=self._check(name)
        try:
            validate_value(arguments,self._specs[name].parameters)
        except (ProtocolError,ValueError,TypeError):
            raise KnowledgeError("invalid_arguments") from None
        if self.authorize is not None and self.authorize(self.request,"tool_request",{"name":name,"arguments":arguments}) is not True:
            raise KnowledgeError("tool_not_authorized")
        result=getattr(self,"_"+name)(data,**arguments)
        if self.authorize is not None and self.authorize(self.request,"tool_result",{"name":name,"data":result,"status":"ok","error_code":None}) is not True:
            raise KnowledgeError("tool_result_not_authorized")
        return result

    def _page(self,rows,scope,cursor="",limit=6,**extra):
        if len(self._cursors)>=MAX_CURSORS and not cursor:
            raise KnowledgeError("cursor_capacity")
        offset=0
        scope_hash=digest([self.request.logical_request_id,self.snapshot.snapshot_hash,scope])
        if cursor:
            state=self._cursors.get(cursor)
            if not state or state[0]!=scope_hash:
                raise KnowledgeError("invalid_cursor")
            offset=state[1]
        records=[]
        # Budget includes response envelope overhead, not just record count.
        base={"version":VERSION,"context_version":self.snapshot.data["context_version"],
              "snapshot_hash":self.snapshot.snapshot_hash,"trust":"untrusted_reference_data",**extra}
        while offset+len(records)<len(rows) and len(records)<limit:
            trial=records+[rows[offset+len(records)]]
            if len(canonical({**base,"records":trial,"next_cursor":"x"*64,"truncated":True}).encode("utf-8"))>MAX_PAGE_BYTES:
                if not records:raise KnowledgeError("record_too_large")
                break
            records=trial
        end=offset+len(records)
        token=None
        if end<len(rows):
            if len(self._cursors)>=MAX_CURSORS:raise KnowledgeError("cursor_capacity")
            token=secrets.token_hex(24)
            self._cursors[token]=(scope_hash,end)
        return {**base,"records":records,"next_cursor":token,"truncated":end<len(rows)}

    def _read_customer_context(self,data,sections,cursor="",limit=6):
        if len(set(sections))!=len(sections):
            raise KnowledgeError("duplicate_sections")
        rows=[]
        for section in sections:
            value=data[section]
            if isinstance(value,dict):
                rows.append({"section":section,"value":value})
            else:
                rows.extend({"section":section,"value":x} for x in value)
        return self._page(rows,["customer",sections],cursor,limit,
                          source_version=REFERENCE.VERSION)

    def _read_communication_history(self,data,thread_id,cursor="",limit=6):
        if not self.snapshot.access.thread_id or thread_id!=self.snapshot.access.thread_id:
            raise KnowledgeError("thread_not_authorized")
        return self._page(data["history"],["thread",thread_id],cursor,limit,
                          thread_id=thread_id,history_scope="authorized_thread_only",
                          mailbox_completeness_verified=False)

    def _search_product_catalog(self,data,query,category="",limit=10,cursor=""):
        terms=query.strip().casefold().split()
        matches=[]
        for p in data["products"]:
            hay=" ".join(str(p.get(k) or "") for k in ("code","aliases","name","category","cas","chemical_name","applications")).casefold()
            if category and str(p.get("category") or "").casefold()!=category.casefold():
                continue
            if terms and not all(t in hay for t in terms):
                if MASTER.key(query) not in [MASTER.key(p["code"]),*[MASTER.key(a) for a in (p.get("aliases") or [])]]:
                    continue
            matches.append(p)
        return self._page(matches,["catalogue",query,category],cursor,limit,
                          catalogue_scope="all_authorized_seller_grades",absence_is_not_buyer_fact=True)

    def _read_product_details(self,data,grade,sections=None,cursor="",limit=6):
        if not grade.strip() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _().+-]{0,127}",grade) or ".." in grade:
            raise KnowledgeError("invalid_grade")
        sections=sections or ["identity","specifications"]
        if len(set(sections))!=len(sections):
            raise KnowledgeError("duplicate_sections")
        code=MASTER.catalogue_index(data["products"]).get(MASTER.key(grade))
        p=next((p for p in data["products"] if MASTER.key(p["code"])==code),None)
        rows=[]
        if p and "identity" in sections:rows.append({"section":"identity","value":p})
        specs=[x for x in data["specs"] if x["grade"]==code] if p else []
        if "specifications" in sections:
            rows.extend({"section":"specifications","value":x} for x in specs)
        return self._page(rows,["details",grade,sections],cursor,limit,
                          grade=code,grade_status="listed" if p else "unknown",
                          specifications_status="approved_source_available" if specs else "unknown",
                          inventory_status="unknown",price_status="unknown",
                          technical_fit_confirmed=False)

    def _read_skill(self,data,skill_id,section_id="",cursor="",limit=6):
        if skill_id:_identifier(skill_id)
        elif section_id:raise KnowledgeError("skill_id_required")
        if section_id:_identifier(section_id)
        rows=[x for x in data["skills"] if (not skill_id or x["skill_id"]==skill_id) and
              (not section_id or x["section_id"]==section_id)]
        if not rows and skill_id:
            raise KnowledgeError("skill_not_authorized_or_missing")
        if not section_id:
            seen=set()
            index=[]
            for row in rows:
                key=(row["skill_id"],row["section_id"])
                if key not in seen:
                    seen.add(key)
                    index.append({k:row[k] for k in ("skill_id","section_id","heading","source_ref","source_sha256","version")})
            rows=index
        return self._page(rows,["skill",skill_id,section_id],cursor,limit,
                          advisory_only=True,not_writing_policy=True)
