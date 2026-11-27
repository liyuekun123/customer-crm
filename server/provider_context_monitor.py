"""Provider INPUT monitor: sizes, requirements and provenance; NO raw customer text.

This is a pure, local, no-LLM measurement of the exact assembled request.
It does not claim to know token counts, model reasoning state or actual
commercial appropriateness. Critical mail/suppression rules remain backend
deterministic checks, not inferred from prompt text.
"""
from __future__ import annotations
import hashlib
import json
import statistics

VERSION="provider-context-input-audit-v1"
CUSTOMER_COPY={
    "generate_initial_outreach_v1","generate_customer_followup_v1",
    "generate_bounce_recovery_whatsapp_v1","generate_opportunity_whatsapp_v1",
    "generate_linkedin_outreach_v1","generate_whatsapp_reply_assist_v1",
    "analyze_customer_reply_v1",
}
ALERT_OVER_BYTES={"classify_prospect_relevance_v1":35000,
                  "classify_inbound_inquiry_v1":35000,
                  "generate_initial_outreach_v1":110000}


def json_bytes(value)->int:
    return len(json.dumps(value,ensure_ascii=False,sort_keys=True,
                          default=str).encode("utf-8"))


def measure(task_name,context,manifests,*,actual_input_bytes,
            transport="codex",prompt_version=None,
            actual_skill_text_bytes=None):
    """Report only lengths/counts/boolean guards, never prompts or PII."""
    ctx=context if isinstance(context,dict) else {}
    sizes={k:json_bytes(v) for k,v in ctx.items()}
    skill_bytes=(int(actual_skill_text_bytes)
                 if actual_skill_text_bytes is not None else
                 sum(int(x.get("bytes") or 0) for x in manifests))
    full_history=ctx.get("full_historical_relationship") or {}
    archived=ctx.get("legacy_knowledge") or {}
    history=full_history or archived
    history_events=len((full_history.get(
        "chronological_events_most_recent_first") or [])
        if isinstance(full_history,dict) else [])
    if not history_events and isinstance(archived,dict):
        history_events=len(archived.get("recent_legacy_events") or [])
    contact=ctx.get("contact") or {}
    prospect=ctx.get("prospect") or {}
    customer=ctx.get("customer") or {}
    biz=ctx.get("luoke_business_context") or {}
    policy=biz.get("customer_copy_policy") or {}
    brand=str(ctx.get("company_id") or ctx.get("supplier_brand")
              or biz.get("public_brand") or "")
    provider_source=bool(manifests and all(
        x.get("source_backed_sections") and x.get("source_sha256")
        for x in manifests))
    warnings=[]
    if not provider_source:warnings.append("skill_source_provenance_missing")
    if not (customer or prospect or ctx.get("customer_id")) and (
            task_name in CUSTOMER_COPY or
            task_name=="classify_prospect_relevance_v1"):
        warnings.append("customer_identity_context_missing")
    if task_name=="generate_initial_outreach_v1":
        if not contact:warnings.append("first_touch_contact_context_missing")
        if not ctx.get("strategy") and not (
                ctx.get("model_input_schema")=="ai-writing-input-v1"
                and ctx.get("commercial_objective")):
            warnings.append("first_touch_strategy_missing")
        if not brand:warnings.append("active_company_identity_missing")
        if not policy.get("mandatory"):
            warnings.append("mandatory_customer_copy_policy_missing")
        if (ctx.get("legacy_customer_id") or ctx.get("legacy_match")
                or (isinstance(archived,dict) and
                    archived.get("legacy_customer_id"))) and not full_history:
            warnings.append("linked_luoke_relationship_context_missing")
        if full_history and (not isinstance(full_history,dict) or
                             not full_history.get("historical_company") or
                             "archive_contact_ledger" not in full_history):
            warnings.append("historical_contact_ledger_missing")
    if actual_input_bytes>ALERT_OVER_BYTES.get(task_name,160000):
        warnings.append("request_context_over_review_threshold")
    if skill_bytes>40000:
        warnings.append("routed_skill_context_over_review_threshold")
    report={
        "version":VERSION,"task_name":task_name,
        "transport":transport,"prompt_version":str(prompt_version or ""),
        "total_input_bytes":int(actual_input_bytes),
        "skill_excerpt_bytes":skill_bytes,
        "expert_original_excerpt_count":sum(x.get("model_delivery_mode")=="expert_original_excerpt" for x in manifests),
        "reference_index_only_count":sum(x.get("model_delivery_mode")=="reference_index_only" for x in manifests),
        "actual_original_excerpt_bytes":sum(int(x.get("model_excerpt_bytes") or 0) for x in manifests),
        "context_json_bytes":json_bytes(ctx),
        "largest_context_components":dict(sorted(
            sizes.items(),key=lambda item:item[1],reverse=True)[:8]),
        "skill_source_verified":provider_source,
        "skill_section_count":sum(len(x.get("selected_sections") or [])
                                  for x in manifests),
        "has_company_identity":bool(brand or ctx.get("company_identity")),
        "has_contact_context":bool(contact),
        "has_allowed_product_scope":"allowed_products" in ctx,
        "has_historical_relationship":bool(history),
        "historical_event_count":history_events,
        "historical_contact_count":len(full_history.get(
            "archive_contact_ledger") or []) if isinstance(full_history,dict) else 0,
        "warnings":warnings,
        "safe_to_claim_full_requirements_coverage":not warnings,
        "raw_customer_content_stored":False,
        "actual_tokens_available":False,
    }
    return report


def aggregate(conn,*,since,limit=12):
    exists=conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='provider_prompt_context_audit'").fetchone()
    if not exists:
        return {"monitored_calls":0,"task_summaries":[],
                "warning_counts":{},"recent_warnings":[],
                "status":"awaiting_first_monitored_provider_call"}
    rows=[dict(x) for x in conn.execute(
        """SELECT p.id,p.task_name,p.started_at,p.status,
                  m.input_bytes,m.skill_bytes,m.context_bytes,
                  m.context_metrics_json
             FROM provider_call_audit p
             JOIN provider_prompt_context_audit m ON m.audit_id=p.id
            WHERE p.started_at>=? ORDER BY p.started_at DESC LIMIT 1200""",
        (since,))]
    by_task={}
    warn={}
    samples=[]
    for row in rows:
        task=row["task_name"]
        d=by_task.setdefault(task,{"task_name":task,"calls":0,
                                   "_total":[],"skill_bytes_total":0,
                                   "context_bytes_total":0,"warnings":0})
        d["calls"]+=1
        d["_total"].append(row["input_bytes"])
        d["skill_bytes_total"]+=row["skill_bytes"]
        d["context_bytes_total"]+=row["context_bytes"]
        metrics=json.loads(row["context_metrics_json"])
        for w in metrics.get("warnings") or []:
            warn[w]=warn.get(w,0)+1
            d["warnings"]+=1
        if metrics.get("warnings") and len(samples)<max(1,min(int(limit),40)):
            samples.append({"audit_id":row["id"],"task_name":task,
                            "started_at":row["started_at"],
                            "warnings":metrics["warnings"],
                            "largest_components":metrics.get(
                                "largest_context_components",{})})
    for d in by_task.values():
        lengths=sorted(d.pop("_total"))
        d["average_input_bytes"]=sum(lengths)//len(lengths)
        d["p95_input_bytes"]=lengths[min(len(lengths)-1,
                                        int((len(lengths)-1)*.95))]
        d["average_skill_bytes"]=d.pop("skill_bytes_total")//len(lengths)
        d["average_customer_context_bytes"]=d.pop("context_bytes_total")//len(lengths)
    return {"monitored_calls":len(rows),"task_summaries":list(by_task.values()),
            "warning_counts":warn,"recent_warnings":samples,
            "status":"monitored","actual_tokens_available":False,
            "no_raw_prompt_storage":True}
