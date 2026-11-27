"""Compatibility API data for existing '共享知识' tab.

Read canonical KD-01 historical knowledge, never write old CRM. The legacy
presentation shape is maintained so the original knowledge.js continues to
work, while new /api/lanjing endpoints use the independent Lanjing DB.
"""
from __future__ import annotations

from typing import Any
import customer_knowledge_service as KB
import lanjing_workspace_service as OPS
import legacy_archive_guard as ARCH


def overview() -> dict:
    active=OPS.current_state()
    legacy=KB.status()
    counts=legacy["counts"]
    return {
        "ok":True,
        "active_company":{
            "company_id":"LANJING",
            "sender_email":active["config"]["sender_email"],
            "business_counts":active["totals"],
            "outbound_enabled":bool(active["config"]["outbound_enabled"]),
            "operational_status":active["config"]["operational_status"],
        },
        "historical_company":{
            "company_id":"LUOKE",
            "frozen":ARCH.is_frozen(),
            "mode":"readonly_archive",
        },
        "shared_knowledge":{
            "counts":{
                "shared_customer_identity":counts["customer_identity"],
                "shared_contact_reference":counts["contact_identity"],
                "luoke_evidence_pointer":counts["knowledge_evidence"],
                "contact_restrictions":counts["contact_restrictions"],
            },
            "provenance_sha256":legacy["source_sha256"],
        },
        "context_note":"Old Luoke facts support new Lanjing introductory outreach; no old activity counts as Lanjing.",
    }


def search(q: str, *, limit: int=25) -> dict:
    result=KB.search_companies(q,limit=limit)
    items=[]
    for item in result["matches"]:
        # Client needs counts and restrictions with the original legacy API shape.
        detail=KB.history(item["legacy_customer_id"],max_evidence=120)
        restricted=detail["restrictions"]
        items.append({
            "shared_id":detail["identity_id"],
            "legacy_customer_id":item["legacy_customer_id"],
            "company_name":item["name"],
            "domain":item["domain"],
            "country":item["country"],
            "legacy_status_only":item["historical_status_only"],
            "old_last_touch_readonly":item["historical_last_touch_only"],
            "contact_count":len(detail["contacts"]),
            "evidence_count":len(detail["evidence"]),
            "historical_do_not_contact_flags":sum(
                r["severity"]=="hard_block" for r in restricted
            ),
            "historical_manual_review_flags":sum(
                r["severity"]=="manual_review_hold" for r in restricted
            ),
            "lanjing_state":"not_contacted",
        })
    return {
        "ok":True,
        "query":q,
        "count":len(items),
        "total_matches":result["total_matches"],
        "items":items,
        "identity_resolution":result["identity_resolution"],
        "historical_company":"LUOKE",
        "active_company":"LANJING",
    }


def detail(legacy_customer_id: str, *, max_evidence: int=25) -> dict:
    result=KB.history(legacy_customer_id,max_evidence=max_evidence)
    company=result["company"]
    old=result["historical_only"]
    contacts=result["contacts"]
    evidence=result["evidence"]
    restrictions=result["restrictions"]
    return {
        "ok":True,
        "historical_company":"LUOKE",
        "active_company":"LANJING",
        "shared_identity":{
            "shared_id":result["identity_id"],
            "legacy_customer_id":company["legacy_customer_id"],
            "company_name":company["name"],
            "domain":company["domain"],
            "country":company["country"],
            "customer_type":company["customer_type"],
        },
        "historical_luoke":{
            "old_stage_only":old["status"],
            "old_last_touch":old["last_contact_at"],
            "excluded":old["excluded"],
            "exclude_reason":old["exclusion_reason"],
        },
        "lanjing_new_relation":{
            "state":"not_contacted",
            "outbound_count":0,
            "quote_count":0,
            "sample_count":0,
        },
        "historical_contacts":[{
            "legacy_contact_id":c["legacy_contact_id"],
            "name":c["name"],
            "role":c["role"],
            "email":c["business_email"],
            "whatsapp":c["whatsapp"],
            "last_verified_at":c["last_verified_at"],
            "do_not_send":bool(c["legacy_is_do_not_send"]),
        } for c in contacts],
        "historical_evidence":[{
            "evidence_id":e["evidence_id"],
            "source_table":e["legacy_record_type"],
            "source_record_id":e["legacy_record_id"],
            "evidence_kind":e["evidence_kind"],
            "channel":e["channel"],
            "direction":e["direction"],
            "occurred_at":e["observed_at"],
            "summary_excerpt":e["summary"],
            "product_mentions":", ".join(e["product_codes"]),
            "confidence":e["confidence"],
        } for e in evidence],
        "contact_restrictions":[{
            "restriction_id":r["restriction_id"],
            "severity":r["severity"],
            "category":r["category"],
            "reason_excerpt":r["reason"],
            "source_record_id":r["evidence_ref"],
            "address_or_phone":r["address"],
        } for r in restrictions],
        "first_touch_required":True,
        "old_business_progress_inherited":False,
    }
