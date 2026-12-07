"""Native provider dispatch at the existing CRM logical-receipt boundary.

No activation until the reviewed release gate opens. Public scope is derived
only from structured business identity fields, not mail text, prices, contact
emails or URLs nominated by the Agent. Worker budget integration is separate.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import email_ai_provider as A
import provider_profiles as P
import provider_research_policy as RESEARCH
import antigravity_crm_task as TASK
import antigravity_business_runtime as RUNTIME
import antigravity_agent_transport as TRANSPORT
from agent_web_tools import safe_url
from antigravity_public_tool import validate_scope

# Public business research vocabulary, not buyer-use assertions.
PUBLIC_WORDS = (
    "official company website homepage site about business products applications polymer additives plastics",
    "purchasing procurement sourcing technical production management team contact buyer purchasing manager director head department",
    "masterbatch compound rubber manufacturer distributor industry directory association",
    "exhibition exhibitor trade catalogue materials supplier polyethylene polypropylene LinkedIn profile association members plant factory engineering",
    "country headquarters location address city region office registration chamber",
)
OPTIONAL_CONTEXT_ONLY=frozenset({"analyze_customer_reply_v1","generate_customer_followup_v1",
    "generate_whatsapp_reply_assist_v1","generate_opportunity_whatsapp_v1"})

# Wall-clock allowance, not a reasoning-token cap or a retry.
SEMANTIC_TIMEOUT_SECONDS=180
RESEARCH_TIMEOUT_SECONDS=480

def execution_timeout(task):
    return RESEARCH_TIMEOUT_SECONDS if RESEARCH.enabled(task) else SEMANTIC_TIMEOUT_SECONDS

def no_network_scope():
    return {"allowed_hosts":[],"search_queries":[],"max_searches":0,"max_reads":0}


def _identity_fields(context):
    """Only known top-level and nested CRM identity projections."""
    rows=[context]
    rows.extend(context[k] for k in ("prospect","customer","public_company") if isinstance(context.get(k),dict))
    hosts=set()
    names=set()
    for row in rows:
        for key in ("official_domain","domain"):
            value=row.get(key)
            if not isinstance(value,str) or not value.strip():
                continue
            try:
                raw=value.strip()
                url=safe_url(raw if raw.startswith("https://") else "https://"+raw+"/")
                host=urlsplit(url).hostname
                # Domain fields may not authorize arbitrary paths or URLs.
                if urlsplit(url).path!="/":raise ValueError("domain_field_path")
                hosts.add(host[4:] if host.startswith("www.") else host)
            except ValueError:
                raise A.ProviderQuotaError("Neon 公开研究域名无效；未调用") from None
        name=row.get("company_name") or (row.get("name") if row is not context else None)
        if isinstance(name,str) and name.strip():
            names.add(name.strip())
        # Only the existing public company projection may supply aliases.
        if row is context.get("public_company"):
            aliases=row.get("official_identity_aliases")
            for alias in aliases[:4] if isinstance(aliases,list) else []:
                if isinstance(alias,str) and alias.strip():names.add(alias.strip())
    if len(hosts)>1:
        raise A.ProviderQuotaError("Neon 公开研究公司域名存在冲突；未调用")
    return hosts,names


def build_scope(task,context):
    hosts,names=_identity_fields(context)
    host=next(iter(hosts),None)
    # Allow only the recorded domain and its standard www counterpart.
    # Additional public hosts require separate trusted source authorization.
    identity=host
    public_names=[]
    for name in sorted(names):
        clean=" ".join(re.sub(r"[^\w .-]"," ",name).split())
        if clean and len(clean)<=160:
            public_names.append(clean)
    # Use the domain as the anchor rather than private names or contact fields.
    public_names=public_names[:6]
    queries=([identity] if identity else [])+public_names+list(PUBLIC_WORDS)
    # Geographic context supports searches in the actual buyer market.
    public_company=context.get("public_company")
    prospect=context.get("prospect")
    customer_ctx=context.get("customer")
    country=(
        (public_company.get("country") if isinstance(public_company,dict) else None)
        or (prospect.get("country") if isinstance(prospect,dict) else None)
        or (customer_ctx.get("country") if isinstance(customer_ctx,dict) else None)
        or context.get("country")
    )
    if isinstance(country,str) and country.strip() and len(country)<=80:
        from lanjing_procurement_contact_research_service import _english_country
        country_en=_english_country(country) or country
        clean=" ".join(re.sub(r"[^\w .-]"," ",country_en).split())
        if clean and len(queries)<12:queries.append(clean)
    budget=context.get("research_budget")
    budget=budget if isinstance(budget,dict) else {}
    search=budget.get("max_search_rounds",2)
    reads=budget.get("max_sources",8)
    remain=context.get("remaining_source_attempts",reads)
    if any(type(v) is not int or v<0 for v in (search,reads,remain)):
        raise A.ProviderQuotaError("Neon 研究预算异常；未调用")
    if task=="discover_procurement_contacts_v1":
        # Existing procurement original-document ceiling; no new business budget.
        from lanjing_procurement_contact_research_service import MAX_DOCUMENT_FETCH
        reads=min(budget.get("max_sources",MAX_DOCUMENT_FETCH),MAX_DOCUMENT_FETCH)
        remain=context.get("remaining_source_attempts",reads)
    if not host and task in OPTIONAL_CONTEXT_ONLY:return no_network_scope()
    card_geo_search=False
    if (not host and task=="generate_initial_outreach_v1"
            and isinstance(context.get("strategy"),dict)
            and context["strategy"].get("first_contact_mode")=="named_card_first_without_verified_website"):
        # When country is missing on a card-only first touch, authorize bounded
        # search-only investigation so AI can discover the company's country/location
        # before drafting (never arbitrary page reads).
        has_country=isinstance(country,str) and bool(country.strip())
        if not has_country and public_names and search>0:
            card_geo_search=True
            search=min(4,search)
            reads=0
            remain=0
        else:
            return no_network_scope()
    # Only dedicated public research can seek a missing company domain
    # (plus bounded location search for card-only first touch missing country).
    # Other writing tasks keep their existing identity prerequisite.
    if not host and not card_geo_search and task not in ("research_prospect_business_v2","discover_procurement_contacts_v1"):
        raise A.ProviderQuotaError("Neon 公开研究缺少已授权公司域名；未调用")
    scope={"allowed_hosts":[host,"www."+host] if host else [],
        "search_queries":queries,"dynamic_queries":True,"public_identity_names":public_names,
        "allow_public_urls":True,
        "max_searches":min(12,search) if host or public_names else 0,
        "max_reads":min(12,reads,remain)}
    urls=[]
    if task=="research_prospect_business_v2":
        # Only the existing verified secondary-evidence projection may
        # authorize additional exact public URLs. Never trust a bare lead,
        # mail body, model-proposed URL or an entire third-party host.
        from prospect_research_ledger_v2 import SECONDARY_VERIFICATION
        refs=context.get("secondary_public_references")
        for row in refs[:12] if isinstance(refs,list) else []:
            if not isinstance(row,dict) or row.get("verification")!=SECONDARY_VERIFICATION:
                continue
            try:
                url=safe_url(row.get("source_url"))
            except ValueError:
                continue
            if url not in urls and urlsplit(url).hostname not in scope["allowed_hosts"]:
                urls.append(url)
    elif task=="discover_procurement_contacts_v1":
        # The existing Worker has opened these originals. They are still
        # evidence candidates, not verified role/email or sending authority.
        leads=context.get("original_source_leads")
        for row in leads[:12] if isinstance(leads,list) else []:
            if not isinstance(row,dict) or row.get("source_is_original") is not True:
                continue
            try:url=safe_url(row.get("source_url"))
            except ValueError:continue
            if url not in urls and urlsplit(url).hostname not in scope["allowed_hosts"]:
                urls.append(url)
    if urls:scope["allowed_urls"]=urls
    # Search and read are separate capabilities. Do not discard a valid
    # remaining allowance merely because the other has been exhausted.
    if not scope["allowed_hosts"] and not urls and not scope.get("allow_public_urls"):
        scope["max_reads"]=0
    if not scope["max_reads"]:
        scope["allowed_hosts"]=[]
        scope["allow_public_urls"]=False
        scope.pop("allowed_urls",None)
    elif task=="discover_procurement_contacts_v1":
        import local_chrome_cdp as CDP
        if CDP.is_available():
            allowed=list(scope.get("allowed_hosts") or [])
            for extra_host in CDP.RESEARCH_CDP_HOSTS:
                if extra_host not in allowed and len(allowed)<24:
                    allowed.append(extra_host)
            scope["allowed_hosts"]=allowed
    if not scope["max_searches"]:
        scope["search_queries"]=[]
        scope.pop("dynamic_queries",None)
        scope.pop("public_identity_names",None)
    if not scope["max_searches"] and not scope["max_reads"]:
        if task in OPTIONAL_CONTEXT_ONLY:return no_network_scope()
        raise A.ProviderQuotaError("Neon 没有剩余的授权研究能力；未调用")
    return validate_scope(scope)


def invoke(task,prompt_version,context,profile):
    if not P.native_activation_ready() or profile!=P.NEON_PROFILE:
        raise A.EmailAIError("Neon 原生业务调用尚未完成上线验收")
    import agent_writing_entrypoints as WRITING
    if WRITING.active():
        raise A.EmailAIError("隔离写作网关计划不能转入 Neon 原生调用")
    exe=A.resolve_antigravity_bin()
    if not exe:
        raise A.ProviderQuotaError("Neon CLI 不可用；未调用")
    token=A._PINNED_PROFILE.set(profile)
    try:
        t_start=time.monotonic()
        t_flush=time.monotonic()
        A.flush_native_provider_audits(limit=8)
        flush_ms=round((time.monotonic()-t_flush)*1000,2)
        # Scope is built before launching any model or writing a native
        # receipt. The outer logical receipt treats definitive no-call
        # errors as rearmable, never as permission to invoke another model.
        model=P.neon_model_for_task(task,prompt_version=prompt_version)
        t_prep=time.monotonic()
        if RESEARCH.enabled(task):
            prepared=TASK.prepare_research(task,prompt_version,context,scope=build_scope(task,context),model=model)
        else:
            prepared=TASK.prepare(task,prompt_version,context,model=model)
        prepare_ms=round((time.monotonic()-t_prep)*1000,2)
        audit=A._provider_audit_meta(task,prompt_version,context,prepared.skill_route,
                                    prepared.skill_manifests,time.strftime("%Y-%m-%d %H:%M:%S"))
        audit["provider_mode"]="antigravity"
        audit["model"]=model
        audit["skill_routing"]={**audit["skill_routing"],
            "provider_profile_id":profile["id"],"provider_profile_name":profile["name"],
            "native_effort_model":model,
            "knowledge_input_version":prepared.knowledge_input_version,
            "research_mode":prepared.research_mode}
        audit["context_metrics"]=prepared.context_metrics
        audit["context_sources"]=prepared.context_sources
        audit["skill_routing"]["native_timeout_seconds"]=execution_timeout(task)
        stage_timings={"audit_flush_ms":flush_ms,"prepare_ms":prepare_ms}
        launch_reserved=False
        def reserve_audit(key):
            nonlocal launch_reserved
            # The existing owner daily budget depends on durable audit rows.
            # A crash after this point must count conservatively, not disappear.
            audit["receipt_source"]="native_execution_reserved"
            audit["receipt_id"]=key[:20]
            audit["skill_routing"]["native_research_reservation"]={
                "max_search_attempts":prepared.research_scope["max_searches"],
                "max_read_attempts":prepared.research_scope["max_reads"]}
            if not A._persist_provider_call_audit(audit,status="running"):
                raise A.ProviderQuotaError("Neon 采购研究调用预算记录失败；未调用")
            launch_reserved=True
        try:
            result,meta=RUNTIME.execute_admitted(prepared,settings=A.RUNTIME_SETTINGS_PATH,executable=exe,
                timeout_seconds=execution_timeout(task),
                before_launch=reserve_audit if task=="discover_procurement_contacts_v1" else None,
                stage_timings=stage_timings)
        except A.ProviderQuotaError as exc:
            stage_timings["total_ms"]=round((time.monotonic()-t_start)*1000,2)
            audit["skill_routing"]["native_stage_timings_ms"]=stage_timings
            audit["receipt_source"]="deduplicated_no_call"
            audit["receipt_outcome"]="quota_paused"
            cause=exc.__cause__
            if isinstance(cause,TRANSPORT.AgentError):
                audit["skill_routing"]["native_error_code"]=cause.code
                detail=getattr(cause,"detail",None)
                if detail:
                    audit["skill_routing"]["native_error_detail"]=detail
                err_text=f"preflight:{cause.code}"
                if detail:
                    err_text=f"{err_text} ({detail[:140]})"
            else:
                msg=str(exc or "").strip()
                err_text=msg[:180] if msg else "native quota or admission wait"
            A._finish_provider_audit({},audit,error=err_text)
            raise
        except A.ProviderResultUncertain as exc:
            stage_timings["total_ms"]=round((time.monotonic()-t_start)*1000,2)
            audit["skill_routing"]["native_stage_timings_ms"]=stage_timings
            audit["receipt_source"]=("native_result_uncertain" if launch_reserved or task!="discover_procurement_contacts_v1"
                                     else "deduplicated_no_call")
            audit["receipt_outcome"]="result_uncertain"
            cause=exc.__cause__
            code=cause.code if isinstance(cause,TRANSPORT.AgentError) else "native_result_uncertain"
            detail=getattr(cause,"detail",None) if isinstance(cause,TRANSPORT.AgentError) else None
            audit["skill_routing"]["native_error_code"]=code
            if detail:
                audit["skill_routing"]["native_error_detail"]=detail
            err_text=f"{code} ({detail[:140]})" if detail else code
            A._finish_provider_audit({},audit,error=err_text)
            raise
        stage_timings["total_ms"]=round((time.monotonic()-t_start)*1000,2)
        audit["receipt_source"]=meta["receipt_source"]
        audit["receipt_id"]=meta["receipt_id"]
        audit["skill_routing"]["native_usage"]={**meta["usage"],"new_provider_call":meta["new_provider_call"]}
        audit["skill_routing"]["native_duration_seconds"]=meta["duration_seconds"]
        audit["skill_routing"]["native_stage_timings_ms"]=stage_timings
        if "research_activity" in meta:
            activity=meta["research_activity"]
            audit["research_activity"]={
                "mode":"native_public_research","status":"recorded",
                "web_calls":activity["search_attempts"]+activity["read_attempts"],
                "source_attempts":activity["read_attempts"],"opened_originals":activity["reads"],
                "local_commands":0,"search_attempts":activity["search_attempts"],
                "originals":activity["originals"]}
        delivered=A._finish_provider_audit(result,audit)
        delivered["_provider_audit"]["new_provider_call"]=meta["new_provider_call"]
        delivered["_provider_audit"]["native_usage"]=meta["usage"]
        return delivered
    finally:
        A._PINNED_PROFILE.reset(token)
