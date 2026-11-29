"""AG-06 isolated source and claim ledger; never grants CRM write authority.

Semantic support is an explicit independent review input, not a keyword score
or the requesting model's self-reported confidence. Production review and
identity attestation are not connected by this module.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import re

from agent_contracts import AgentRequest, canonical, digest
from agent_provider_adapter import ToolSpec, validate_value, ProtocolError
from agent_web_tools import decode_page, MAX_BYTES, MAX_EXCERPT, Fetched
import ai_evidence_provenance as PROVENANCE
import prospect_research_evidence_v2 as VERIFY
import prospect_website_research as WEBSITE
import prospect_source_identity_resolver as IDENTITY
import ai_product_master_service as MASTER
import ai_material_claim_registry as MATERIAL
from provider_result_receipt import _write_atomic

VERSION="agent-evidence-v1"
MAX_RECORDS=256
MAX_STORE_BYTES=48_000_000
MAX_CLAIMS=128
SCOPES=("company_identity","business","application","procurement_category",
        "procurement_grade","employment","email","supplier_grade","supplier_spec",
        "historical_demand","other")
KINDS=("buyer_fact","buyer_interest","supplier_capability","hypothesis")
STATUSES=("confirmed_fact","historical_fact","supported_inference","hypothesis","unknown","contradicted")
STR={"type":"string"}
VERIFY_SPEC=ToolSpec("verify_evidence",
    "Check bound originals and exact excerpts. Scope is the topic (e.g. employment or email); claim_kind is the type of assertion (e.g. buyer_fact or hypothesis), never the topic. For a current purchasing role use scope=employment, claim_kind=buyer_fact; for a published personal mailbox assess scope=email separately. Use exact evidence IDs and quotes. Self-reported confidence is not proof.",
    {"type":"object","properties":{
        "evidence_ids":{"type":"array","items":dict(STR,maxLength=128),"minItems":1,"maxItems":10},
        "claim":dict(STR,maxLength=1000),
        "scope":dict(STR,enum=list(SCOPES),description="Topic of the claim; employment and email belong here, not in claim_kind."),
        "claim_kind":dict(STR,enum=list(KINDS),description="Assertion type. Use buyer_fact for a factual customer/contact assertion; hypothesis for a tentative possibility. Never use employment or email here."),
        "requested_status":dict(STR,enum=list(STATUSES),description="Requested evidential assessment, not a confirmed fact. Independent review may downgrade it."),
        "model_confidence":{"type":"number","minimum":0,"maximum":1},
        "grade":dict(STR,maxLength=128),"contact_id":dict(STR,maxLength=128),
        "original_offset":{"type":"integer","minimum":0,"maximum":2000000,"description":"Optional original text pagination; only for exactly one evidence ID. Omit for multi-source claim review."},
        "original_length":{"type":"integer","minimum":1,"maximum":4000,"description":"Optional original text page length; only for exactly one evidence ID. Omit for multi-source claim review."},
        "quotes":{"type":"array","items":{"type":"object","properties":{
            "evidence_id":dict(STR,maxLength=128),"excerpt":dict(STR,maxLength=1200)},
            "required":["evidence_id","excerpt"],"additionalProperties":False},"maxItems":10}},
        "required":["evidence_ids","claim"],"additionalProperties":False})


class EvidenceError(ValueError):
    def __init__(self,code):
        super().__init__(code)
        self.code=code


@dataclass(frozen=True)
class TargetAttestation:
    """Trusted service decision, not a model argument or domain guess."""
    logical_request_id: str
    owner_user_id: str
    target_id: str
    official_domain: str
    identity_verified: bool
    source_ref: str
    country: str = ""

    def matches(self,request):
        return (self.logical_request_id==request.logical_request_id and
                self.owner_user_id==request.owner_user_id and
                self.target_id==(request.customer_id or request.prospect_id) and
                bool(self.source_ref) and self.identity_verified is True)


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    source_type: str
    source_ref: str | None
    source_url: str | None
    final_url: str | None
    fetched_at: str | None
    source_date: str | None
    date_kind: str
    content_sha256: str
    text_sha256: str
    logical_request_id: str
    owner_user_id: str
    target_id: str | None
    contact_id: str | None
    tool_name: str
    tool_call_id: str
    verification_status: str
    freshness: str
    conflicts: tuple
    allowed_fact_scopes: tuple
    grade: str | None
    original_kind: str
    proof_refs: tuple = ()


@dataclass(frozen=True)
class ScopeAttestation:
    """Current, independently verified source-specific proof supplied by CRM.

    This is not a model claim or a QEV call. A verified mailbox is a separate
    assertion from verified current employment or authenticated buyer demand.
    """
    logical_request_id: str
    target_id: str
    owner_user_id: str
    source_ref: str
    text_sha256: str
    scope: str
    proof_ref: str
    valid_until: str
    contact_id: str | None = None
    grade: str | None = None

    def matches(self,request):
        return (self.logical_request_id==request.logical_request_id
                and self.target_id==(request.customer_id or request.prospect_id)
                and self.owner_user_id==request.owner_user_id
                and bool(self.source_ref and self.proof_ref)
                and bool(re.fullmatch(r"[a-f0-9]{64}",self.text_sha256))
                and self.scope in ("procurement_category","procurement_grade","employment","email"))

    def current(self):
        try:
            expiry=datetime.fromisoformat(self.valid_until)
            return expiry.tzinfo is not None and datetime.now(timezone.utc)<=expiry
        except (ValueError,TypeError):return False


@dataclass(frozen=True)
class ClaimRecord:
    claim_id: str
    statement: str
    scope: str
    evidence_ids: tuple
    claim_kind: str
    requested_status: str
    support_status: str
    model_confidence: float | None
    grade: str | None
    contact_id: str | None
    verification: dict


def _now():
    return datetime.now(timezone.utc).isoformat()


def _hash_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def _normalize(text):
    return VERIFY._normalize(text)


def _record_id(request,kind,ref,text_hash):
    return digest([VERSION,request.logical_request_id,request.owner_user_id,kind,ref,text_hash])


def _text_for(value):
    for key in ("claim_value","body","summary","text"):
        if isinstance(value.get(key),str) and value[key].strip():
            return value[key]
    return canonical(value)


def existing_material_review(context,draft):
    """Keep existing commercial high-impact checks authoritative, no new copy gate."""
    return MATERIAL.verify(context,draft)


class EvidenceLedger:
    """Private bounded per-session storage under the existing session lock.

    Original webpage bytes and normalized extracted text are stored separately
    from the journal and rehashed on every read. Internal originals are the
    authorized redacted projection, never an unrestricted CRM file or DB row.
    """
    def __init__(self,folder,request,*,attestation=None,authorize,review=None,
                 scope_attestations=(),catalogue=(),review_revision=None,source_recheck=None):
        if not isinstance(request,AgentRequest) or not callable(authorize):
            raise EvidenceError("evidence_scope_invalid")
        if attestation is not None and (not isinstance(attestation,TargetAttestation) or not attestation.matches(request)):
            raise EvidenceError("evidence_identity_binding_invalid")
        self.request=request
        self.attestation=attestation
        self.authorize=authorize
        self.review=review
        self.source_recheck=source_recheck
        self.proofs=tuple(scope_attestations)
        if any(not isinstance(p,ScopeAttestation) or not p.matches(request) for p in self.proofs):
            raise EvidenceError("evidence_scope_attestation_invalid")
        if review is not None and (not callable(review) or not isinstance(review_revision,str) or not review_revision):
            raise EvidenceError("semantic_review_revision_required")
        self.aliases=MASTER.catalogue_index(list(catalogue))
        self.root=Path(folder)/"evidence"
        self.root.mkdir(mode=0o700,exist_ok=True)
        if self.root.is_symlink():raise EvidenceError("evidence_storage_unsafe")
        os.chmod(self.root,0o700)
        self.bytes=sum(p.stat().st_size for p in self.root.glob("*.json"))
        self.binding=digest({"version":VERSION,"attestation":asdict(attestation) if attestation else None,
            "scope_attestations":[asdict(p) for p in self.proofs],"catalogue_aliases":self.aliases,
            "review_revision":review_revision})

    def _permit(self,kind,value):
        try:
            allowed=self.authorize(self.request,kind,value)
        except Exception:
            raise EvidenceError("evidence_authorization_unavailable") from None
        if allowed is not True:
            raise EvidenceError("evidence_access_denied")

    def _put(self,record,text,raw=None):
        metadata=json.loads(canonical(asdict(record)))
        if not re.fullmatch(r"[a-f0-9]{64}",record.evidence_id):
            raise EvidenceError("invalid_source_id")
        self._permit("evidence_store",metadata)
        if _hash_bytes(text.encode("utf-8"))!=record.text_sha256:
            raise EvidenceError("evidence_integrity_mismatch")
        if raw is not None and _hash_bytes(raw)!=record.content_sha256:
            raise EvidenceError("evidence_integrity_mismatch")
        payload={"record":metadata,"text":text,"raw_base64":base64.b64encode(raw).decode("ascii") if raw is not None else None}
        blob=canonical({"payload":payload,"sha256":digest(payload)}).encode("utf-8")
        path=self.root/(record.evidence_id+".json")
        if path.is_symlink():raise EvidenceError("evidence_storage_unsafe")
        if path.exists():
            current=self.read(record.evidence_id)
            if current["record"]["content_sha256"]!=record.content_sha256:
                raise EvidenceError("evidence_integrity_mismatch")
            return current["record"]
        if len(list(self.root.glob("*.json")))>=MAX_RECORDS or self.bytes+len(blob)>MAX_STORE_BYTES:
            raise EvidenceError("evidence_capacity")
        _write_atomic(path,blob)
        self.bytes+=len(blob)
        return metadata

    def read(self,evidence_id,expected=None):
        if not isinstance(evidence_id,str) or not re.fullmatch(r"[a-f0-9]{64}",evidence_id):
            raise EvidenceError("unknown_source")
        path=self.root/(evidence_id+".json")
        if path.is_symlink() or not path.is_file():
            raise EvidenceError("unknown_source")
        try:
            if path.stat().st_size>MAX_STORE_BYTES:raise ValueError
            stored=json.loads(path.read_text(encoding="utf-8"))
            payload=stored["payload"]
            record=payload["record"]
            text=payload["text"]
            if (stored["sha256"]!=digest(payload) or record["evidence_id"]!=evidence_id
                or record["logical_request_id"]!=self.request.logical_request_id
                or record["owner_user_id"]!=self.request.owner_user_id
                or record["target_id"]!=(self.request.customer_id or self.request.prospect_id)
                or (expected is not None and record!=expected)
                or _hash_bytes(text.encode("utf-8"))!=record["text_sha256"]):
                raise ValueError
            raw=payload["raw_base64"]
            if raw is not None and _hash_bytes(base64.b64decode(raw,validate=True))!=record["content_sha256"]:
                raise ValueError
            if raw is None and record["content_sha256"]!=record["text_sha256"]:
                raise ValueError
        except Exception:
            raise EvidenceError("evidence_integrity_mismatch") from None
        self._permit("evidence_read",record)
        if self.source_recheck is not None:
            try:self.source_recheck(record)
            except Exception:raise EvidenceError("evidence_access_denied") from None
        return payload

    def _make(self,*,name,call_id,source_type,text,ref=None,url=None,final=None,
              fetched=None,date=None,date_kind="unknown",raw=None,status="unverified",
              scopes=(),grade=None,contact=None,conflicts=(),freshness="unknown",eid=None,
              original_kind="authorized_projection",proof_refs=()):
        th=_hash_bytes(text.encode("utf-8"))
        ch=_hash_bytes(raw) if raw is not None else th
        rid=eid or _record_id(self.request,source_type,ref or final or url,th)
        record=EvidenceRecord(rid,source_type,ref,url,final,fetched,date,date_kind,ch,th,
            self.request.logical_request_id,self.request.owner_user_id,
            self.request.customer_id or self.request.prospect_id,contact,name,call_id,status,
            freshness,tuple(conflicts),tuple(scopes),grade,original_kind,tuple(proof_refs))
        return self._put(record,text,raw)

    def collect(self,name,call_id,data,*,web=None,knowledge=None):
        out={}
        if name=="verify_evidence":return out
        if name=="open_webpage":
            sid=data.get("source_id")
            original=web.originals.get(sid) if web else None
            if not isinstance(original,Fetched) or len(original.body)>MAX_BYTES:
                raise EvidenceError("original_missing")
            decoded,_=decode_page(original)
            text,_=WEBSITE._parse_html(decoded) if "html" in original.content_type.lower() else (decoded,[])
            text=" ".join(text.split())
            if (_hash_bytes(original.body)!=data.get("content_sha256")
                    or _hash_bytes(text.encode("utf-8"))!=data.get("text_sha256")
                    or original.final_url!=data.get("final_url")
                    or original.requested_url!=data.get("source_url")
                    or original.fetched_at!=data.get("fetched_at")
                    or text[:MAX_EXCERPT]!=data.get("excerpt")
                    or (len(text)>MAX_EXCERPT)!=data.get("truncated")
                    or sid!=digest([web._scope,original.final_url,_hash_bytes(original.body)])):
                raise EvidenceError("original_integrity_mismatch")
            domain=self.attestation.official_domain if self.attestation else ""
            official=bool(domain and VERIFY._safe_official_url(domain,original.final_url)
                and PROVENANCE.official_site_bound({"site":original.final_url},domain))
            conflicts=()
            if domain and not official:conflicts=("not_bound_official_domain",)
            if official and self.attestation.country:
                conflict=IDENTITY.official_country_identity_conflict(self.attestation.country,original.final_url,text)
                if conflict:
                    conflicts=("official_country_identity_conflict",)
                    official=False
            item=self._make(name=name,call_id=call_id,source_type="official_original" if official else "public_original",
                text=text,url=original.requested_url,final=original.final_url,fetched=original.fetched_at,
                date=original.source_date,date_kind="http_last_modified_unverified",raw=original.body,
                status="bound_official_original" if official else "public_original_candidate",
                scopes=("company_identity","business","application") if official else (),
                conflicts=conflicts,freshness="observed_at_fetch_not_current_purchase_proof",
                eid=sid,original_kind="web_original_bytes",
                proof_refs=(self.attestation.source_ref,) if official else ())
            return {item["evidence_id"]:item}
        if name in ("web_search","find_official_website","search_public_contacts"):
            for hit in data.get("hits",[]):
                if not isinstance(hit,dict) or not hit.get("url"):continue
                item=self._make(name=name,call_id=call_id,source_type="search_hint",
                    text=canonical({k:hit.get(k) for k in ("title","snippet","provider","url")}),
                    url=hit["url"],ref=hit["url"],status="unopened_hint",original_kind="search_metadata")
                out[item["evidence_id"]]=item
            return out
        if knowledge is None:return out
        snap=knowledge.snapshot.data
        for row in data.get("records",[]):
            if not isinstance(row,dict):continue
            value=row.get("value") if isinstance(row.get("value"),dict) else row
            section=row.get("section")
            bucket=("products" if name=="search_product_catalog" or section=="identity" else
                    "specs" if section=="specifications" else
                    "history" if name=="read_communication_history" else
                    "skills" if name=="read_skill" else section)
            if bucket not in snap:continue
            authorized=snap[bucket]
            if isinstance(authorized,dict):
                if value!=authorized:raise EvidenceError("projection_binding_mismatch")
            elif value not in authorized:
                # Skill index rows are metadata, not original text.
                if bucket=="skills" and "text" not in value:continue
                raise EvidenceError("projection_binding_mismatch")
            ref=value.get("source_ref") or ("bound_projection:"+str(bucket))
            text=_text_for(value)
            typ,status,scopes="internal_reference","authorized_reference",()
            grade=None;contact=None
            date=value.get("observed_at") or value.get("occurred_at") or value.get("source_date")
            if bucket=="legacy":
                typ,status,scopes="legacy_history","historical_only",("historical_demand",)
            elif bucket=="products":
                typ,status,scopes="seller_catalogue","seller_master",("supplier_grade",)
                grade=MASTER.key(value.get("code"))
            elif bucket=="specs":
                typ,status,scopes="approved_spec","approved_document_projection",("supplier_spec",)
                grade=MASTER.key(value.get("grade"))
            elif bucket=="history":
                typ,status="bound_correspondence","actual_message_not_buyer_authentication"
                if value.get("direction")=="inbound" and value.get("buyer_sender_bound") is True:
                    status="bound_buyer_statement"
            elif bucket=="evidence":
                if value.get("source_type")=="owner_attested_card" and value.get("verification_level")=="owner_attested":
                    typ,status="owner_attested_card","historical_or_interest_reference"
                elif value.get("source_type")=="verified_official_company_website" and value.get("verification_level")=="official_first_party_verified":
                    domain=self.attestation.official_domain if self.attestation else ""
                    if domain and value.get("source_url") and VERIFY._safe_official_url(domain,value["source_url"]):
                        typ,status="verified_internal_official_excerpt","existing_first_party_projection"
                        scopes=("company_identity","business","application")
            elif bucket=="recipient":
                contact=value.get("id")
                typ,status="contact_reference","identity_or_mailbox_not_reverified"
            elif bucket=="skills":
                typ,status="skill_reference","advisory_only"
            # Bind distinct current-role, mailbox and demand proofs to this
            # exact source and text. A model cannot supply or promote them.
            matching=[p for p in self.proofs if p.source_ref==ref and
                      p.text_sha256==_hash_bytes(text.encode("utf-8")) and p.current()]
            qualified=[]
            proof_refs=[]
            for proof in matching:
                if proof.scope.startswith("procurement_"):
                    if status!="bound_buyer_statement":continue
                    if proof.scope=="procurement_grade" and not proof.grade:continue
                elif proof.scope in ("employment","email"):
                    if bucket not in ("recipient","evidence") or not proof.contact_id:continue
                    actual=contact or value.get("subject_entity_id")
                    if proof.contact_id!=actual:continue
                    contact=actual
                qualified.append(proof.scope)
                proof_refs.append(proof.proof_ref)
            scopes=tuple(dict.fromkeys([*scopes,*qualified]))
            item=self._make(name=name,call_id=call_id,source_type=typ,text=text,ref=ref,
                url=value.get("source_url"),date=date,date_kind="internal_record_date" if date else "unknown",
                status=status,scopes=scopes,grade=grade,contact=contact,
                freshness="historical" if bucket=="legacy" else
                    "current_scope_attestation" if qualified else "not_reverified_current",
                original_kind="authorized_redacted_projection",proof_refs=proof_refs)
            out[item["evidence_id"]]=item
        return out

    def assess(self,args,sources):
        try:validate_value(args,VERIFY_SPEC.parameters)
        except (ProtocolError,ValueError,TypeError):raise EvidenceError("invalid_claim_arguments") from None
        records=[]; originals={}; invalid=[]
        for eid in dict.fromkeys(args["evidence_ids"]):
            if eid not in sources:
                records.append({"evidence_id":eid,"status":"unknown_source"});invalid.append(eid);continue
            try:
                payload=self.read(eid,expected=sources[eid])
            except EvidenceError as exc:
                records.append({"evidence_id":eid,"status":exc.code});invalid.append(eid);continue
            originals[eid]=payload
            records.append({"evidence_id":eid,"status":"session_source_exists","source":payload["record"]})
        result={"records":records,"semantic_support":"not_assessed","claim_confirmed":False,
                "trust":"source_and_claim_review"}
        if "original_offset" in args or "original_length" in args:
            if len(args["evidence_ids"])!=1 or invalid:
                raise EvidenceError("original_read_requires_one_authorized_source")
            eid=args["evidence_ids"][0]
            text=originals[eid]["text"]
            offset=args.get("original_offset",0)
            length=args.get("original_length",4000)
            if offset>len(text):raise EvidenceError("original_offset_out_of_range")
            end=min(offset+length,len(text))
            result["original_text"]={"evidence_id":eid,"text":text[offset:end],
                "offset":offset,"next_offset":end if end<len(text) else None,
                "total_characters":len(text),"trust":"untrusted_original_data"}
        if "scope" not in args:return result,None
        scope=args["scope"];kind=args.get("claim_kind","hypothesis")
        desired=args.get("requested_status","hypothesis")
        grade_key=MASTER.key(args.get("grade"))
        grade=self.aliases.get(grade_key,grade_key) or None
        contact=args.get("contact_id")
        quotes={}
        invalid_quotes=[]
        for q in args.get("quotes",[]):
            eid=q["evidence_id"];excerpt=q["excerpt"]
            if eid not in originals or not _normalize(excerpt) or _normalize(excerpt) not in _normalize(originals[eid]["text"]):
                invalid_quotes.append(eid);continue
            quotes[eid]=excerpt
        qualified=[]
        for eid in quotes:
            rec=originals[eid]["record"]
            if scope not in rec["allowed_fact_scopes"]:continue
            if scope in ("supplier_grade","supplier_spec") and (not grade or grade!=rec["grade"]):continue
            if scope in ("employment","email") and (not contact or contact!=rec["contact_id"]):continue
            if scope in ("employment","email","procurement_grade","procurement_category"):
                if not any(p.scope==scope and p.source_ref==rec["source_ref"]
                           and p.text_sha256==rec["text_sha256"] and p.current()
                           and (scope not in ("employment","email") or p.contact_id==contact)
                           and (scope!="procurement_grade" or (grade and self.aliases.get(MASTER.key(p.grade),MASTER.key(p.grade))==grade))
                           for p in self.proofs):continue
            qualified.append(eid)
        assessment="not_assessed"
        supporting=[]
        if quotes and not invalid and not invalid_quotes and callable(self.review):
            # Review receives exact authorized originals, not model confidence.
            # Must return a recognized semantic decision; never performs I/O here.
            review=self.review(self.request,{"statement":args["claim"],"scope":scope,
                "grade":grade,"contact_id":contact,"claim_kind":kind},
                [{"evidence_id":eid,"quote":quotes[eid],"source":originals[eid]["record"],
                  "fact_scope_eligible":eid in qualified,
                  "original_text":originals[eid]["text"]}
                 for eid in quotes])
            if isinstance(review,dict):
                assessment=review.get("decision")
                ids=review.get("supporting_evidence_ids")
                if isinstance(ids,list) and all(isinstance(eid,str) and eid in quotes for eid in ids):
                    supporting=list(dict.fromkeys(ids))
            else:
                assessment=review
                # A string-only review cannot prove which source supports a
                # mixed-scope claim. Require a source-specific review there.
                if set(quotes)==set(qualified):
                    supporting=list(qualified)
            if assessment not in ("supports","inference","contradicts","insufficient"):
                assessment="insufficient"
        fact_support=[eid for eid in supporting if eid in qualified]
        status="unknown"
        if invalid or invalid_quotes:status="unknown"
        elif assessment=="contradicts":status="contradicted"
        elif desired=="hypothesis":status="hypothesis"
        elif desired=="historical_fact" and scope=="historical_demand" and fact_support and assessment=="supports":
            status="historical_fact"
        elif (desired=="confirmed_fact" and scope!="historical_demand" and fact_support and assessment=="supports"
              and kind!="hypothesis" and (scope.startswith("supplier_")== (kind=="supplier_capability"))):
            status="confirmed_fact"
        elif (desired=="supported_inference" and assessment in ("supports","inference")
              and any(originals[eid]["record"]["source_type"] not in ("search_hint","legacy_history","skill_reference") for eid in quotes)):
            status="supported_inference"
        elif desired in ("confirmed_fact","supported_inference","historical_fact"):
            status="hypothesis" if quotes else "unknown"
        verification={"semantic_review":assessment,"invalid_sources":invalid,
            "invalid_quotes":invalid_quotes,"qualified_fact_sources":qualified,
            "fact_support_sources":fact_support,
            "quote_evidence_ids":list(quotes),"model_confidence_is_self_reported":True,
            "requires_review":status in ("unknown","hypothesis","contradicted") or status!=desired}
        cid=digest([self.request.logical_request_id,args,verification,status])
        claim=ClaimRecord(cid,args["claim"],scope,tuple(args["evidence_ids"]),kind,desired,status,
                          args.get("model_confidence"),grade,contact,verification)
        result.update(claim=json.loads(canonical(asdict(claim))),semantic_support=assessment,
                      claim_confirmed=status=="confirmed_fact")
        return result,claim

    def recheck_claim(self,claim,sources):
        """Cached confirmation cannot outlive the specific current proof."""
        if claim.get("support_status")!="confirmed_fact":return
        scope=claim.get("scope")
        if scope not in ("employment","email","procurement_grade","procurement_category"):return
        for eid in claim["verification"]["fact_support_sources"]:
            rec=self.read(eid,expected=sources[eid])["record"]
            if any(p.scope==scope and p.source_ref==rec["source_ref"] and
                   p.text_sha256==rec["text_sha256"] and p.current() and
                   (scope not in ("employment","email") or p.contact_id==claim.get("contact_id")) and
                   (scope!="procurement_grade" or self.aliases.get(MASTER.key(p.grade),MASTER.key(p.grade))==claim.get("grade"))
                   for p in self.proofs):
                return
        raise EvidenceError("claim_attestation_expired")
