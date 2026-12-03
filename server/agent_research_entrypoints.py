"""AG-08 isolated prospect/procurement adapter over AG-07 route/receipt bridge.

A trusted worker supplies a prebound plan; no production plan factory, network
transport, or customer write permission is introduced here.
"""
import os
from html import escape
from agent_contracts import AgentRequest, Capability, Mode, Status, digest, canonical
from agent_knowledge_tools import KnowledgeSnapshot
from agent_runtime import AgentRuntime
from agent_research_loop import ResearchLoop, SessionJournal
from agent_security import SecurityPolicy, private_spool_guard, scan
from agent_evidence import EvidenceLedger
import agent_writing_entrypoints as ENTRY
import polymer_application_knowledge as APPLICATION

from provider_research_policy import GATEWAY_VERSION
VERSION="agent-research-entry-v3:"+APPLICATION.VERSION+":"+GATEWAY_VERSION
TASKS=frozenset(("research_prospect_business_v2","discover_procurement_contacts_v1"))
# The full old worker payload is hashed, not disclosed. Only trusted service
# projections of public company facts and previous public evidence are allowed.
FIELDS=frozenset(("company_name","official_domain","country","known_public_leads",
    "verified_prior_research","secondary_public_references","known_first_party_pages",
    "previous_source_urls","unresolved_evidence_gaps","prior_unresolved_conflicts",
    "next_source_options","unresolved_questions","prior_unopened_leads",
    "research_difficulty","remaining_source_attempts","research_objective"))


def research_context(request,snapshot):
    if not isinstance(snapshot,KnowledgeSnapshot) or not snapshot.access.matches(request) or digest(snapshot.data)!=snapshot.snapshot_hash:
        raise ENTRY.WritingAdapterError("research_snapshot_scope")
    data=request.context
    if set(data)!={"provider_input_hash","research_frame"} or not isinstance(data["research_frame"],dict):
        raise ENTRY.WritingAdapterError("research_binding_missing")
    frame=data["research_frame"]
    if set(frame)-FIELDS or not frame.get("company_name") or not isinstance(frame.get("remaining_source_attempts"),int) or frame["remaining_source_attempts"]<0:
        raise ENTRY.WritingAdapterError("research_frame_invalid")
    company=snapshot.data["company"]
    if frame["company_name"]!=company.get("name") or (frame.get("official_domain") or "")!=(company.get("domain") or "") or (frame.get("country") or "")!=(company.get("country") or ""):
        raise ENTRY.WritingAdapterError("research_target_mismatch")
    scan(frame)
    if len(canonical(frame).encode("utf-8"))>24000:raise ENTRY.WritingAdapterError("research_frame_too_large")
    data=snapshot.data
    data["research_frame"]=frame
    return KnowledgeSnapshot(snapshot.access,digest(data),canonical(data))


def system_instructions(request):
    import email_ai_provider as AIP
    if request.task_name not in TASKS:return ""
    return ("\n"+AIP._task_instruction(request.task_name,{})+
        "\nUse actual declared read-only tools autonomously. Prior public leads are hints, not proof. "
        "Verify company identity and country separately from products and applications. "
        "Do not upgrade a name-only, stale employment, guessed mailbox or sales inbox to a verified purchasing contact. "
        "Report literal names even without emails, and exact original evidence. "
        "No QEV, approval, promotion, outbound or CRM mutation authority. "
        "Report unresolved conflicts and source limitations in the original task schema."+
        APPLICATION.instructions(request.task_name))


class ResearchPlan(ENTRY.WritingPlan):
    """Share the exact AG-07 routing, parent receipt and no-replay contract."""
    def __init__(self,request,runtime,*,isolated_test_enabled=False):
        if not isolated_test_enabled or os.environ.get("CRM_TEST_MODE")!="1":
            raise ENTRY.WritingAdapterError("research_gateway_disabled")
        if not isinstance(request,AgentRequest) or request.task_name not in TASKS or request.policy_version!=VERSION:
            raise ENTRY.WritingAdapterError("research_task_invalid")
        if request.provider_route.mode not in (Mode.FUNCTION,Mode.STRUCTURED) or request.provider_route.capability!=Capability.SUPPORTED:
            raise ENTRY.WritingAdapterError("research_route_unverified")
        if not isinstance(runtime,AgentRuntime) or not isinstance(runtime._research_loop,ResearchLoop):
            raise ENTRY.WritingAdapterError("research_runtime_required")
        loop=runtime._research_loop
        sec=loop.security
        if not isinstance(sec,SecurityPolicy) or sec.request!=request or loop.gateway.request!=request or not loop.budget_policy or not loop.gateway.web:
            raise ENTRY.WritingAdapterError("research_security_budget_required")
        if not sec.knowledge_snapshot or "research_frame" not in sec.grant.categories or sec.knowledge_snapshot.data.get("research_frame")!=request.context.get("research_frame"):
            raise ENTRY.WritingAdapterError("research_scope_missing")
        if "read_communication_history" in request.allowed_tools or any(sec.knowledge_snapshot.data.get(k) for k in ("history","legacy")):
            raise ENTRY.WritingAdapterError("research_private_history_denied")
        if sec.grant.categories & {"history","legacy","recipient","writing"}:
            raise ENTRY.WritingAdapterError("research_private_category_denied")
        if loop.budget_policy.source_attempts>request.context["research_frame"]["remaining_source_attempts"]:
            raise ENTRY.WritingAdapterError("research_source_budget_exceeded")
        self.request=request
        self.runtime=runtime

    def validate_input(self,task_name,prompt_version,context,schema):
        r=self.request
        if (task_name!=r.task_name or prompt_version!=r.prompt_version
            or digest(context)!=r.context["provider_input_hash"] or schema!=r.business_schema):
            raise ENTRY.WritingAdapterError("research_input_changed")
        if context.get("customer_id")!=r.customer_id or (context.get("task_id") is not None and context["task_id"]!=r.task_id):
            raise ENTRY.WritingAdapterError("research_identity_changed")
        c=context.get("public_company") or {"name":context.get("company_name"),"domain":context.get("official_domain"),"country":context.get("country")}
        f=r.context["research_frame"]
        if (c.get("name")!=f["company_name"] or (c.get("domain") or "")!=(f.get("official_domain") or "") or (c.get("country") or "")!=(f.get("country") or "")):
            raise ENTRY.WritingAdapterError("research_company_changed")
        if self.runtime._research_loop.security(r,"session",{"logical_request_id":r.logical_request_id}) is not True:
            raise ENTRY.WritingAdapterError("research_authorization_changed")

    def execute(self,*args,**kwargs):
        try:value=super().execute(*args,**kwargs)
        except ENTRY.WritingAdapterError as exc:
            if str(exc).startswith("agent_writing_"):
                # Existing prospect Worker recognizes this cause and
                # quarantines without purchasing another provider result.
                from provider_result_receipt import OutcomeUncertain
                raise OutcomeUncertain("gateway research outcome uncertain") from exc
            raise
        value["_provider_audit"]["research_policy"]=VERSION
        value["_provider_audit"]["research_mode"]="isolated_gateway_autonomous"
        return value

    def opened_originals(self,report):
        """Re-read the exact terminal source index, not model-supplied URLs."""
        r=self.request
        loop=self.runtime._research_loop
        if report.get("_provider_audit",{}).get("agent_logical_request_id")!=r.logical_request_id:
            raise ENTRY.WritingAdapterError("research_result_binding")
        if loop.security(r,"session",{"logical_request_id":r.logical_request_id}) is not True:
            raise ENTRY.WritingAdapterError("research_authorization_changed")
        with SessionJournal(loop.root,r,private_guard=private_spool_guard) as j:
            if not j.last or j.last["phase"]!="terminal" or j.last["data"]["status"]!=Status.COMPLETED.value:
                raise ENTRY.WritingAdapterError("research_terminal_missing")
            data=j.last["data"]
            ignored={"_provider_audit","outbound_authorized","sku_purchase_verified","evidence_status"}
            if {k:v for k,v in report.items() if k not in ignored}!={k:v for k,v in data["final"].items() if k not in ignored}:
                raise ENTRY.WritingAdapterError("research_terminal_result_changed")
            state=data["state"]
            if state.get("security_binding")!=loop.security.binding or loop.business_admit(r,r.logical_request_id,False) is not True:
                raise ENTRY.WritingAdapterError("research_application_scope_changed")
            def recheck(record):
                for url in (record["source_url"],record["final_url"]):
                    if not loop.gateway.web._permit("url",url):
                        raise ENTRY.WritingAdapterError("research_source_revoked")
            ledger=EvidenceLedger(j.folder,r,authorize=loop.security,source_recheck=recheck)
            from urllib.parse import urlparse
            def _root_host(u):
                return (urlparse(str(u or "")).hostname or "").lower().removeprefix("www.")
            pages={}
            for eid,record in state["sources"].items():
                if record["source_type"] not in ("official_original","public_original"):
                    continue
                if _root_host(record["source_url"]) != _root_host(record["final_url"]):
                    continue
                if "official_country_identity_conflict" in record.get("conflicts",[]):continue
                payload=ledger.read(eid,expected=record)
                if payload.get("raw_base64") is None:continue
                pages[record["source_url"]]=(record,payload["text"])
                if record.get("final_url"):
                    pages[record["final_url"]]=(record,payload["text"])
            return pages

    def verify_prospect(self,report,domain,company):
        from prospect_research_evidence_v2 import verify,verify_secondary
        pages=self.opened_originals(report)
        rows=report.get("evidence") or []
        official={url:text for url,(rec,text) in pages.items() if rec["source_type"]=="official_original"}
        secondary={url:text for url,(rec,text) in pages.items() if rec["source_type"]=="public_original"}
        def fetch(mapping):
            return lambda url:"<p>"+escape(mapping[url])+"</p>"
        out=verify(domain,[x for x in rows if x.get("source_url") in official],
                   fetcher=fetch(official),dns_checker=lambda _:None,max_sources=len(official))
        out["secondary"]=verify_secondary(company,domain,[x for x in rows if x.get("source_url") in secondary],
                   fetcher=fetch(secondary),dns_checker=lambda _:None,max_sources=len(secondary))
        out["rejected"] += [{"url":str(x.get("source_url") or "")[:300],"reason":"not_in_authorized_gateway_originals"}
                            for x in rows if x.get("source_url") not in official and x.get("source_url") not in secondary]
        # Actual connection attempts belong to existing mirrored AG-09 source
        # reservations; re-reading originals is never a second source charge.
        out["source_attempts"]=0
        out["secondary"]["source_attempts"]=0
        out["gateway_reused_originals"]=len(pages)
        out["gateway_source_attempts_reserved"]=int(report["_provider_audit"]["research_activity"].get("source_attempts_reserved") or 0)
        return out


def active_plan(task):
    plan=ENTRY.current_plan()
    if plan is None:return None
    if not isinstance(plan,ResearchPlan) or plan.request.task_name!=task:
        raise ENTRY.WritingAdapterError("research_scope_mismatch")
    return plan


def worker_plan(task,context,profile,*,owner=None,task_id=None):
    plan=active_plan(task)
    if plan is None:return None
    r=plan.request
    if (owner is not None and r.owner_user_id!=owner) or (task_id is not None and r.task_id!=task_id):
        raise ENTRY.WritingAdapterError("research_worker_binding_changed")
    if not plan.matches_profile(profile):
        raise ENTRY.WritingAdapterError("research_route_changed")
    plan.validate_input(task,r.prompt_version,context,r.business_schema)
    return plan
