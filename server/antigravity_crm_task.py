"""A05: CRM business-task contract for native full-Agent execution.

No production router or activation path until A06-A11 are accepted.
The sealed lane deliberately has no research tools. It is not a substitute
for the owner-authorized autonomous research lane.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from copy import deepcopy

import antigravity_agent_transport as TRANSPORT
import email_ai_provider as AIP
import provider_context_monitor as CONTEXT_MONITOR
import quickemailverification_service as QEV
from agent_provider_adapter import validate_value


@dataclass(frozen=True)
class PreparedAssignment:
    task: str
    prompt_version: str
    model: str
    prompt: str = field(repr=False)
    schema: dict = field(repr=False)
    skill_route: dict = field(repr=False)
    skill_manifests: list = field(repr=False)
    context_metrics: dict = field(repr=False)
    knowledge_input_version: str
    research_mode: str = "crm_supplied_evidence"


def prepare(task, prompt_version, context, *, model="gemini-4-neon-high"):
    """Use existing gates, facts, central writing policy and exact task schema.

    Preserve original context for the caller's deterministic business checks.
    No source locators or unresolved file pointers may cross the sealed lane.
    """
    AIP.require_provider_enabled()
    AIP.PUP.require_task(task)
    if task not in TRANSPORT.TASKS or model not in TRANSPORT.MODELS:
        raise TRANSPORT.AgentError("agent_task_or_model_not_allowed",started=False)
    if not isinstance(context,dict):
        raise TRANSPORT.AgentError("agent_invalid_context",started=False)
    QEV.require_provider_context(task,context)
    AIP._require_customer_copy_policy(task,context)
    route,bundle,manifests,schema,prompt,version=AIP._assemble_sealed_provider_task(
        task,prompt_version,deepcopy(context))
    metrics=CONTEXT_MONITOR.measure(task,context,manifests,
        actual_input_bytes=len(prompt.encode("utf-8")),transport="antigravity",
        prompt_version=prompt_version,actual_skill_text_bytes=len(bundle.encode("utf-8")))
    return PreparedAssignment(task,prompt_version,model,prompt,schema,route,
                              manifests,metrics,version)


def execute_isolated(prepared, *, executable, timeout_seconds=120):
    """A05 acceptance only, not callable from CRM production routing.

    A08/A09 must place this behind independent admission and durable
    logical/request receipts before production. Never replay on timeout.
    """
    if not isinstance(prepared,PreparedAssignment):
        raise TRANSPORT.AgentError("agent_assignment_not_prepared",started=False)
    if prepared.research_mode!="crm_supplied_evidence":
        raise TRANSPORT.AgentError("agent_research_not_accepted",started=False)
    AIP.require_provider_enabled()
    AIP.PUP.require_task(prepared.task)
    result=TRANSPORT.run_assignment(prepared.task,prepared.prompt,prepared.schema,
        executable=executable,model=prepared.model,timeout_seconds=timeout_seconds)
    if result.model!=prepared.model:
        raise TRANSPORT.AgentError("agent_model_mismatch",started=True)
    validate_value(result.result,prepared.schema)
    # This is isolated metadata, not a completed business audit receipt.
    # No source activity is inferred from model-reported citations.
    return result.result,{
        "provider_mode":"antigravity","model":result.model,
        "task_name":prepared.task,"prompt_version":prepared.prompt_version,
        "knowledge_input_version":prepared.knowledge_input_version,
        "context_metrics":prepared.context_metrics,
        "research_mode":prepared.research_mode,"usage":dict(result.usage),
        "duration_seconds":result.duration_seconds,
        "conversation_id":result.conversation_id,
        "production_eligible":False,
    }
