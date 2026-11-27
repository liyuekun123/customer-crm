"""Portable, versioned contracts for the Lanjing three-layer writer.

No SQLite, CRM router, SMTP, Provider, global singleton or account credential
dependencies. Both CRM and other authorized systems can exchange these JSON
contracts. A source adapter establishes authority for each claim.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field
import hashlib
import json
from typing import Any

CONTEXT_VERSION="commercial-context-v1"
DRAFT_VERSION="sales-draft-v1"
REVIEW_VERSION="draft-review-v1"
VALID_CLAIMS=frozenset({"buyer_fact","buyer_interest","supplier_capability","hypothesis"})
VALID_STAGES=frozenset({"first_touch","followup","reply","inquiry","quote","sample","negotiation"})
VALID_CHANNELS=frozenset({"email","whatsapp","linkedin"})
SENSITIVE_META={"password","token","api_key","secret","smtp_password"}

def stable_hash(value:dict[str,Any])->str:
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,
        separators=(",",":"),default=str).encode("utf-8")).hexdigest()

@dataclass(frozen=True)
class Evidence:
    claim_key:str
    claim_value:str
    statement_kind:str
    source_type:str
    source_ref:str
    observed_at:str=""
    verification_level:str="unverified"
    # Additive V1 source-binding fields. Existing constructor signatures
    # remain compatible, but a new snapshot has a fresh content hash.
    subject_entity_id:str|None=None
    source_url:str|None=None
    def __post_init__(self):
        if self.statement_kind not in VALID_CLAIMS:
            raise ValueError("unsupported evidence statement_kind")
        if not self.claim_key or not self.claim_value or not self.source_ref:
            raise ValueError("claim, value and source reference required")

@dataclass(frozen=True)
class CommercialContextV1:
    customer_id:str
    contact_id:str|None
    owner_user_id:str
    stage:str
    channel:str
    as_of:str
    company:dict[str,Any]
    recipient:dict[str,Any]
    evidence:list[Evidence]
    seller_catalogue:list[dict[str,Any]]
    seller_offer_candidates:list[dict[str,Any]]
    correspondence:dict[str,Any]
    stage_requirements:dict[str,Any]
    delivery_constraints:dict[str,Any]
    policy_version:str
    context_hash:str=""
    schema_version:str=CONTEXT_VERSION
    def __post_init__(self):
        if self.stage not in VALID_STAGES or self.channel not in VALID_CHANNELS:
            raise ValueError("unknown writer stage/channel")
        if not self.customer_id or not self.owner_user_id or not self.as_of:
            raise ValueError("customer, owner, and as_of required")
        if len(self.seller_catalogue)>1000 or len(self.evidence)>300:
            raise ValueError("context too large")
        if self.schema_version!=CONTEXT_VERSION:
            raise ValueError("unsupported commercial context version")
        body=self.to_dict(include_hash=False)
        digest=stable_hash(body)
        if self.context_hash and self.context_hash!=digest:
            raise ValueError("context hash mismatch")
        object.__setattr__(self,"context_hash",digest)
    def to_dict(self,*,include_hash=True):
        result=asdict(self)
        if not include_hash:result.pop("context_hash",None)
        return result
    @classmethod
    def from_dict(cls,payload):
        values=dict(payload)
        values["evidence"]=[
            x if isinstance(x,Evidence) else Evidence(**x)
            for x in values.get("evidence") or []]
        return cls(**values)

@dataclass(frozen=True)
class DraftProposalV1:
    context_hash:str
    customer_id:str
    channel:str
    stage:str
    subject:str
    body:str
    selected_products:list[str]=field(default_factory=list)
    writing_decision:dict[str,Any]=field(default_factory=dict)
    provider_receipt:str|None=None
    schema_version:str=DRAFT_VERSION
    def __post_init__(self):
        if self.schema_version!=DRAFT_VERSION:
            raise ValueError("unsupported draft contract")
        if not self.context_hash or not self.customer_id or not self.body.strip():
            raise ValueError("incomplete sales draft")
    def to_dict(self):return asdict(self)

@dataclass(frozen=True)
class DraftReviewV1:
    context_hash:str
    hard_errors:list[str]
    soft_advisories:list[str]
    ready_for_human_review:bool
    schema_version:str=REVIEW_VERSION
    def __post_init__(self):
        if self.schema_version!=REVIEW_VERSION:
            raise ValueError("unsupported review contract")
        if self.ready_for_human_review and self.hard_errors:
            raise ValueError("hard error cannot be review-ready")
    def to_dict(self):return asdict(self)
