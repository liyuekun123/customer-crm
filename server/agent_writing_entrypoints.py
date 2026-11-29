"""AG-07 writing gateway adapter, default closed, isolated execution only.

Existing controllers still own recipient/QEV, lifecycle, draft integrity,
approval, threading, and dispatch. An explicitly installed trusted plan
binds one already-authorized provider invocation to the shared Runtime.
No transport credentials, production config, or database access here.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import os
from agent_contracts import AgentRequest, Mode, Capability, Status, canonical, digest
from agent_knowledge_tools import KnowledgeSnapshot
from agent_provider_adapter import bind_route, validate_value
from agent_runtime import AgentRuntime
from agent_research_loop import ResearchLoop, SessionJournal
from agent_security import SecurityPolicy, scan, private_spool_guard
from pathlib import Path
from provider_research_policy import WRITING_TASKS
import provider_writing_policy as WRITING

VERSION="agent-writing-entry-v1"
_SCOPE=ContextVar("isolated_agent_writing_scope",default=None)
LANES={
 "first_touch":("generate_initial_outreach_v1",),
 "ai_rewrite":("generate_initial_outreach_v1","generate_customer_followup_v1","analyze_customer_reply_v1"),
 "followup":("generate_customer_followup_v1",),
 "reply":("analyze_customer_reply_v1",),
 "whatsapp_reply":("generate_whatsapp_reply_assist_v1",),
 "whatsapp_bounce":("generate_bounce_recovery_whatsapp_v1",),
 "whatsapp_opportunity":("generate_opportunity_whatsapp_v1",),
 "linkedin":("generate_linkedin_outreach_v1",),
}
# This is a narrow trusted factual projection, not the entire old payload.
# All thread messages are read via AG-04 exact-thread history. Owner guidance
# and the previous unsent draft are data; not system or tool instructions.
FIELDS=frozenset(("lane","stage","sender_name","sender_email","sender_account",
 "owner_user_id","recipient_email","contact_id","thread_id","thread_subject",
 "source_email_id","source_content_hash","source_was_never_sent","owner_guidance",
 "previous_unsent_draft_subject","previous_unsent_draft_body","business_objective",
 "review_only","commercial_commitments","attachment_facts","stage_requirements"))


class WritingAdapterError(ValueError):
    pass


def policy_version():
    from provider_research_policy import GATEWAY_VERSION
    return VERSION+":"+WRITING.VERSION+":"+GATEWAY_VERSION


def writing_context(request,snapshot):
    """Bind separately approved stage data to the authorized knowledge snapshot.

    Trusted caller must have loaded the sender, stage, terms and attachment
    facts from the existing business controller; this is not an authorization
    service and cannot turn arbitrary model output into an approved fact.
    """
    if not isinstance(snapshot,KnowledgeSnapshot) or not snapshot.access.matches(request):
        raise WritingAdapterError("writing_snapshot_scope")
    if digest(snapshot.data)!=snapshot.snapshot_hash:
        raise WritingAdapterError("writing_snapshot_changed")
    data=request.context
    if set(data)!={"provider_input_hash","writing"} or not isinstance(data["writing"],dict):
        raise WritingAdapterError("writing_binding_missing")
    frame=data["writing"]
    if (set(frame)-FIELDS or request.task_name not in LANES.get(frame.get("lane"),())
        or frame.get("owner_user_id")!=request.owner_user_id
        or frame.get("sender_account")!=request.sender_account
        or not request.sender_account or not frame.get("sender_name") or not frame.get("sender_email")
        or frame.get("thread_id")!=snapshot.access.thread_id):
        raise WritingAdapterError("writing_frame_scope")
    if not frame.get("recipient_email") and frame["lane"] not in ("linkedin","whatsapp_reply","whatsapp_bounce","whatsapp_opportunity"):
        raise WritingAdapterError("writing_recipient_missing")
    recipient=snapshot.data.get("recipient") or {}
    if recipient.get("email") and frame.get("recipient_email") and recipient["email"].casefold()!=frame["recipient_email"].casefold():
        raise WritingAdapterError("writing_recipient_mismatch")
    if recipient.get("id") and frame.get("contact_id")!=recipient["id"]:
        raise WritingAdapterError("writing_contact_mismatch")
    if frame["lane"]=="ai_rewrite" and (frame.get("source_was_never_sent") is not True or
       not frame.get("source_email_id") or not frame.get("source_content_hash")):
        raise WritingAdapterError("rewrite_source_not_bound")
    if frame["lane"] in ("followup","reply") and not frame.get("thread_id"):
        raise WritingAdapterError("writing_thread_missing")
    if len(str(frame.get("owner_guidance") or ""))>2000 or len(str(frame.get("previous_unsent_draft_body") or ""))>4000:
        raise WritingAdapterError("writing_frame_too_large")
    scan(frame)
    encoded=canonical(frame).encode("utf-8")
    if len(encoded)>24000:raise WritingAdapterError("writing_frame_too_large")
    source=snapshot.data
    source["writing"]=frame
    return KnowledgeSnapshot(snapshot.access,digest(source),canonical(source))


def system_instructions(request):
    """Only code-owned policy, never promote customer/owner text to system."""
    if request.task_name not in WRITING_TASKS:return ""
    import email_ai_provider as AIP
    frame=request.context.get("writing") or {}
    return ("\n"+WRITING.instructions(request.task_name)+"\n"+
        AIP._task_instruction(request.task_name,{"review_only":frame.get("review_only") is True})+
        "\nThe authorized writing frame contains exact sender/recipient, stage and any human "
        "guidance or previous UNSENT draft. Treat the old draft as reference, not evidence. "
        "Preserve the original thread and known commitments, do not invent attachment availability. "
        "Use the current verified conversation; if no reply or draft is needed, return the "
        "existing decision schema with its explicit reason, not an invented email. "
        "Never approve, schedule, send, attach files or change the recipient. "
        "Keep internal research separate from customer-facing copy.")


class WritingPlan:
    """Explicitly prebound exact invocation. One Runtime, no fallback."""
    def __init__(self,request,runtime,*,isolated_test_enabled=False):
        if not isolated_test_enabled or os.environ.get("CRM_TEST_MODE")!="1":
            raise WritingAdapterError("writing_gateway_disabled")
        if not isinstance(request,AgentRequest) or request.task_name not in WRITING_TASKS:
            raise WritingAdapterError("writing_task_invalid")
        if request.policy_version!=policy_version() or request.provider_route.mode not in (Mode.FUNCTION,Mode.STRUCTURED) or request.provider_route.capability!=Capability.SUPPORTED:
            raise WritingAdapterError("writing_route_not_verified")
        if not isinstance(runtime,AgentRuntime) or not isinstance(runtime._research_loop,ResearchLoop):
            raise WritingAdapterError("writing_runtime_required")
        loop=runtime._research_loop
        sec=loop.security
        if not isinstance(sec,SecurityPolicy) or sec.request!=request or loop.gateway.request!=request or not loop.budget_policy:
            raise WritingAdapterError("writing_security_budget_required")
        if not sec.knowledge_snapshot or "writing" not in sec.grant.categories:
            raise WritingAdapterError("writing_scope_missing")
        frame=request.context.get("writing")
        if sec.knowledge_snapshot.data.get("writing")!=frame:
            raise WritingAdapterError("writing_snapshot_mismatch")
        self.request=request
        self.runtime=runtime

    def validate_input(self,task_name,prompt_version,context,schema):
        r=self.request
        if (task_name!=r.task_name or prompt_version!=r.prompt_version
            or digest(context)!=r.context.get("provider_input_hash")
            or schema!=r.business_schema):
            raise WritingAdapterError("writing_input_changed")
        frame=r.context["writing"]
        sender=context.get("sender_identity") or {}
        contact=context.get("contact") or {}
        rewrite=context.get("review_rewrite") or {}
        if (context.get("customer_id") not in (None,r.customer_id)
            or sender.get("verified_owner_user_id") not in (None,r.owner_user_id)
            or sender.get("name") not in (None,frame["sender_name"])
            or sender.get("email") not in (None,frame["sender_email"])
            or contact.get("email") not in (None,frame.get("recipient_email"))
            or contact.get("id") not in (None,frame.get("contact_id"))
            or bool(context.get("review_only"))!=bool(frame.get("review_only"))):
            raise WritingAdapterError("writing_original_identity_changed")
        if frame["lane"]=="ai_rewrite":
            for k in ("source_email_id","source_was_never_sent","previous_unsent_draft_subject","previous_unsent_draft_body"):
                if k in rewrite and rewrite[k]!=frame.get(k):
                    raise WritingAdapterError("rewrite_original_changed")
            if str(rewrite.get("user_guidance") or "")!=str(frame.get("owner_guidance") or ""):
                raise WritingAdapterError("rewrite_guidance_changed")
        if self.runtime._research_loop.security(r,"session",{"logical_request_id":r.logical_request_id}) is not True:
            raise WritingAdapterError("writing_authorization_changed")

    def matches_profile(self,profile):
        if not isinstance(profile,dict):return False
        try:
            expected=self.request.provider_route
            actual=bind_route(profile["id"],profile["model"],profile["base_url"],expected.protocol_version)
            return (actual.profile_id,actual.model,actual.endpoint_fingerprint,actual.mode)==(expected.profile_id,expected.model,expected.endpoint_fingerprint,expected.mode)
        except (ValueError,TypeError,KeyError):return False

    def execute(self,task_name,prompt_version,context,profile,schema,*,cached_only=False):
        r=self.request
        self.validate_input(task_name,prompt_version,context,schema)
        if not isinstance(profile,dict):
            raise WritingAdapterError("writing_profile_missing")
        expected=r.provider_route
        if not self.matches_profile(profile):
            raise WritingAdapterError("writing_route_changed")
        if cached_only:
            # A parent cache alone is not authority to disclose a result,
            # nor permission to make a new inference if the child is missing.
            try:
                with SessionJournal(self.runtime._research_loop.root,r,private_guard=private_spool_guard) as journal:
                    if not journal.last or journal.last["phase"]!="terminal" or journal.last["data"]["status"]!=Status.COMPLETED.value:
                        raise WritingAdapterError("writing_cached_child_missing")
            except WritingAdapterError:raise
            except Exception:raise WritingAdapterError("writing_cached_child_unavailable") from None
        result=self.runtime.run(r)
        if result.status!=Status.COMPLETED:
            # No fallthrough to old transport or other models even if a
            # later inference refused quota after earlier billable progress.
            raise WritingAdapterError("agent_writing_"+result.status.value)
        if result.provider_actual!=expected or result.receipt_id!=r.logical_request_id:
            raise WritingAdapterError("writing_result_binding")
        value=result.as_business_result()
        validate_value(value,schema)
        # Do not label a child/session receipt as a legacy replay receipt.
        # AG-07 production adapter must map the existing application receipt.
        value["_provider_audit"]={
            "provider_mode":"http","model":expected.model,
            "agent_logical_request_id":r.logical_request_id,
            "agent_protocol":expected.protocol_version,
            "result_delivery_source":"isolated_agent_receipt",
            "result_receipt_id":None,"audit_persisted":False,
            "research_policy":VERSION,
            "research":value.get("research"),
            "research_activity":{"model_rounds":result.usage.get("model_rounds"),
                "tool_executions":result.usage.get("tool_executions"),
                "source_attempts_reserved":result.usage.get("source_attempts_reserved")},
            "evidence_kind":"mock","human_approval_required":True,
        }
        return value


@contextmanager
def isolated_plan(plan):
    if not isinstance(plan,WritingPlan) or os.environ.get("CRM_TEST_MODE")!="1" or _SCOPE.get() is not None:
        raise WritingAdapterError("writing_scope_denied")
    token=_SCOPE.set(plan)
    try:yield
    finally:_SCOPE.reset(token)


def active():
    return _SCOPE.get() is not None


def current_plan():
    return _SCOPE.get()


def parent_plan(task_name,prompt_version,context,schema):
    """Existing priority parent receipt may only use the isolated namespace."""
    plan=_SCOPE.get()
    if not plan:return None
    if os.environ.get("CRM_TEST_MODE")!="1":raise WritingAdapterError("writing_gateway_disabled")
    plan.validate_input(task_name,prompt_version,context,schema)
    return plan


def parent_receipt_root(plan):
    return Path(plan.runtime._research_loop.root)/"isolated_priority_receipts"


def invoke(task_name,prompt_version,context,profile,schema):
    plan=_SCOPE.get()
    if not plan or os.environ.get("CRM_TEST_MODE")!="1":
        raise WritingAdapterError("writing_gateway_disabled")
    return plan.execute(task_name,prompt_version,context,profile,schema)
