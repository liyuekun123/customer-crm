"""AG-01: transport-neutral server-bound Agent contracts, without IO."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import hashlib
import json
from provider_research_policy import WRITING_TASKS, PROCUREMENT_RESEARCH_TASKS

VERSION = "crm-agent-v1"
POLICY_VERSION = "agent-contract-policy-v1"
WEB_TOOLS = frozenset(("web_search", "open_webpage", "find_official_website",
                       "search_public_contacts", "verify_evidence"))
KNOWLEDGE_TOOLS = frozenset(("read_customer_context", "read_communication_history",
                             "search_product_catalog", "read_product_details", "read_skill"))
SEMANTIC_TASKS = frozenset(("classify_inbound_inquiry_v1", "classify_prospect_relevance_v1",
                            "extract_bounce_replacement_contacts_v1",
                            "verify_official_domain_v1"))
TASK_TOOLS = {**{t: WEB_TOOLS | KNOWLEDGE_TOOLS for t in WRITING_TASKS},
              **{t: WEB_TOOLS | (KNOWLEDGE_TOOLS - {"read_communication_history"})
                 for t in PROCUREMENT_RESEARCH_TASKS},
              **{t: frozenset() for t in SEMANTIC_TASKS}}

class Mode(str, Enum):
    NATIVE = "native_tools"
    FUNCTION = "gateway_function"
    STRUCTURED = "gateway_structured"
    SUPPLIED = "supplied_evidence"

class Capability(str, Enum):
    UNKNOWN = "unknown"
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    DEGRADED = "degraded"

class Status(str, Enum):
    CREATED = "created"
    ADMITTED = "admitted"
    MODEL_PENDING = "model_pending"
    TOOL_PENDING = "tool_pending"
    TOOL_COMPLETED = "tool_completed"
    RESULT_RECEIVED = "result_received"
    VALIDATED = "validated"
    COMPLETED = "completed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    NO_EVIDENCE = "no_evidence"
    DEFERRED = "deferred"
    QUOTA_REFUSED = "quota_refused"
    RESULT_UNCERTAIN = "result_uncertain"
    REJECTED = "rejected"
    CANCELLED = "cancelled"

class AgentContractError(ValueError):
    pass

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()

@dataclass(frozen=True)
class Budget:
    model_rounds: int
    tool_calls: int
    search_calls: int
    page_reads: int
    seconds: int

    def __post_init__(self):
        if any(type(x) is not int or x < 0 for x in
               (self.model_rounds, self.tool_calls, self.search_calls, self.page_reads, self.seconds)):
            raise AgentContractError("invalid budget")
        if not self.model_rounds or not self.seconds:
            raise AgentContractError("empty execution budget")

@dataclass(frozen=True)
class ProviderRoute:
    profile_id: str
    model: str
    endpoint_fingerprint: str
    protocol_version: str
    mode: Mode
    capability: Capability = Capability.UNKNOWN

    def __post_init__(self):
        if not all(isinstance(x, str) and x.strip() for x in
                   (self.profile_id, self.model, self.endpoint_fingerprint, self.protocol_version)):
            raise AgentContractError("missing provider binding")
        if not isinstance(self.mode, Mode) or not isinstance(self.capability, Capability):
            raise AgentContractError("invalid provider capability")

@dataclass(frozen=True)
class AgentRequest:
    contract_version: str
    logical_request_id: str
    task_name: str
    task_id: str
    customer_id: str | None
    prospect_id: str | None
    owner_user_id: str
    sender_account: str | None
    input_snapshot_hash: str
    prompt_version: str
    schema_version: str
    allowed_tools: frozenset[str]
    budget: Budget
    deadline: datetime
    policy_version: str
    provider_route: ProviderRoute
    _snapshot_json: str
    _schema_json: str

    @classmethod
    def bind(cls, *, task_name, task_id, owner_user_id, context, business_schema,
             prompt_version, schema_version, allowed_tools, budget, deadline, provider_route,
             customer_id=None, prospect_id=None, sender_account=None, policy_version=POLICY_VERSION):
        if task_name not in TASK_TOOLS:
            raise AgentContractError("unregistered task")
        if not all(isinstance(x, str) and x.strip() for x in
                   (task_id, owner_user_id, prompt_version, schema_version, policy_version)):
            raise AgentContractError("missing task binding")
        for value in (customer_id, prospect_id, sender_account):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise AgentContractError("invalid optional binding")
        if task_name not in SEMANTIC_TASKS and not (customer_id or prospect_id):
            raise AgentContractError("missing target binding")
        if not isinstance(context, dict) or not isinstance(business_schema, dict) or business_schema.get("type") != "object":
            raise AgentContractError("expected object snapshot and schema")
        if not isinstance(deadline, datetime) or deadline.utcoffset() is None:
            raise AgentContractError("deadline must be timezone aware")
        if not isinstance(budget, Budget) or not isinstance(provider_route, ProviderRoute):
            raise AgentContractError("invalid server budget or route")
        tools = frozenset(allowed_tools)
        if not tools <= TASK_TOOLS[task_name]:
            raise AgentContractError("tool outside task capability")
        if provider_route.mode == Mode.SUPPLIED and tools:
            raise AgentContractError("supplied evidence cannot use gateway tools")
        snapshot, schema = canonical(context), canonical(business_schema)
        snapshot_hash = digest(context)
        logical = digest([VERSION, task_name, task_id, customer_id, prospect_id, owner_user_id,
                          sender_account, snapshot_hash, prompt_version, schema_version,
                          digest(business_schema), policy_version, sorted(tools)])
        return cls(VERSION, logical, task_name, task_id, customer_id, prospect_id,
                   owner_user_id, sender_account, snapshot_hash, prompt_version, schema_version,
                   tools, budget, deadline, policy_version, provider_route, snapshot, schema)

    @property
    def context(self):
        return json.loads(self._snapshot_json)

    @property
    def business_schema(self):
        return json.loads(self._schema_json)

@dataclass(frozen=True)
class ToolRequest:
    call_id: str
    name: str
    arguments: dict

@dataclass(frozen=True)
class ToolResult:
    call_id: str
    status: str
    data: dict
    error_code: str | None = None

@dataclass(frozen=True)
class AgentResult:
    status: Status
    business_result: dict | None
    research: dict
    decision_reason: str | None
    usage: dict
    receipt_id: str | None
    provider_actual: ProviderRoute | None
    completion_reason: str
    error_code: str | None = None

    def as_business_result(self):
        if self.status != Status.COMPLETED or self.business_result is None:
            raise AgentContractError("no completed business result")
        return json.loads(canonical(self.business_result))
