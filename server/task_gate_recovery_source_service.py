"""P4.3 deterministic Gate Recovery source policy and read-only plan builder.

This module decides *where* a blocked Task may look for recovery evidence.
It does not fetch the public web, queue WhatsApp lookups, mutate contacts,
advance Gate attempts, resolve Gates, create drafts, approve, schedule or send.
Those actions belong to the later recovery executor / P4.4 success path.
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

from db import get_conn
import task_gate_service as TGS
import prospect_whatsapp_lookup as PWL


SOURCE_DEFS: dict[str, dict[str, Any]] = {
    "known_accepted_source": {
        "label": "Known accepted source",
        "mode": "automatic_read",
        "network_access": False,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "existing CRM/prospect evidence already accepted or verified",
    },
    "official_website": {
        "label": "Official website",
        "mode": "automatic_public_research",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same-domain public company website only",
    },
    "contact_page": {
        "label": "Official contact page",
        "mode": "automatic_public_research",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same-domain contact/procurement/sales page",
    },
    "team_page": {
        "label": "Official team page",
        "mode": "automatic_public_research",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same-domain team/management/leadership page",
    },
    "distributor_page": {
        "label": "Official distributor page",
        "mode": "automatic_public_research",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same-domain distributor/dealer/partner/where-to-buy page",
    },
    "public_company_directory": {
        "label": "Public company directory",
        "mode": "automatic_configured_directory",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "configured public directory or existing public-directory evidence",
    },
    "industry_association": {
        "label": "Industry association",
        "mode": "automatic_configured_directory",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "configured public association membership directory",
    },
    "whatsapp_registration": {
        "label": "WhatsApp registration",
        "mode": "automatic_lookup",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same-domain official company phone; existence-only lookup may run before send acceptance",
    },
    "linkedin_public": {
        "label": "LinkedIn public information",
        "mode": "public_research_only",
        "network_access": True,
        "auto_execute_allowed": False,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "public LinkedIn URL/profile/company information only; no messaging",
    },
    "provider_retry": {
        "label": "Real AI Provider retry",
        "mode": "scheduled_system_retry",
        "network_access": True,
        "auto_execute_allowed": True,
        "outreach_allowed": False,
        "business_write_allowed": False,
        "provenance": "same real Provider path; no template fallback",
    },
}


GATE_SOURCE_POLICY: dict[str, tuple[str, ...]] = {
    "no_valid_email": (
        "known_accepted_source",
        "contact_page",
        "team_page",
        "official_website",
        "whatsapp_registration",
        "distributor_page",
        "public_company_directory",
        "industry_association",
        "linkedin_public",
    ),
    "no_confirmed_whatsapp": (
        "known_accepted_source",
        "whatsapp_registration",
        "contact_page",
        "official_website",
        "team_page",
        "public_company_directory",
        "industry_association",
        "linkedin_public",
    ),
    "no_contact": (
        "known_accepted_source",
        "contact_page",
        "team_page",
        "official_website",
        "distributor_page",
        "public_company_directory",
        "industry_association",
        "whatsapp_registration",
        "linkedin_public",
    ),
    "ambiguous_identity": (
        "known_accepted_source",
        "official_website",
        "team_page",
        "contact_page",
        "public_company_directory",
        "industry_association",
        "linkedin_public",
    ),
    "no_timezone": (
        "known_accepted_source",
        "official_website",
        "contact_page",
        "public_company_directory",
        "industry_association",
        "linkedin_public",
    ),
    "provider_failure": (
        "provider_retry",
    ),
    "website_unavailable": (
        "known_accepted_source",
        "official_website",
        "public_company_directory",
        "industry_association",
        "linkedin_public",
    ),
    # This Gate explicitly means bounded automated research has already been
    # exhausted. Do not silently start another web/directory loop.
    "repeated_research_exhausted": (
        "known_accepted_source",
        "linkedin_public",
    ),
}


def contract() -> dict[str, Any]:
    return {
        "version": "gate-recovery-sources-v1",
        "sources": SOURCE_DEFS,
        "gate_source_policy": {
            key: list(value) for key, value in GATE_SOURCE_POLICY.items()
        },
        "linkedin": {
            "public_research_only": True,
            "auto_message": False,
            "auto_connect": False,
            "outreach_allowed": False,
        },
        "repeated_research_exhausted": {
            "automatic_web_research": False,
            "automatic_directory_research": False,
            "reason": "bounded recovery already exhausted; keep only existing accepted evidence and public LinkedIn/manual review",
        },
        "send_authority": False,
        "advances_gate_attempt": False,
    }


def _json(raw: str | None, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _domain(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower().strip(".")
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _customer_context(conn, gate: dict) -> dict[str, Any]:
    customer = conn.execute(
        "SELECT * FROM customers WHERE id=?",
        (gate["customer_id"],),
    ).fetchone()
    if not customer:
        raise TGS.GateError(f"customer not found for gate: {gate['id']}")
    customer = dict(customer)
    prospects = [
        dict(r) for r in conn.execute(
            """SELECT * FROM prospect_candidates
               WHERE crm_customer_id=? ORDER BY updated_at DESC,id""",
            (gate["customer_id"],),
        )
    ]
    domain = _domain(customer.get("domain"))
    if not domain:
        for p in prospects:
            domain = _domain(p.get("domain") or p.get("website"))
            if domain:
                break
    return {
        "customer": customer,
        "prospects": prospects,
        "domain": domain,
    }


def _known_accepted_evidence(conn, customer_id: str) -> list[dict]:
    out: list[dict] = []
    customer = conn.execute(
        """SELECT id,name,domain,country,region,tz,source_primary,sources
           FROM customers WHERE id=?""",
        (customer_id,),
    ).fetchone()
    if customer:
        d = dict(customer)
        if d.get("country") or d.get("domain") or d.get("tz"):
            d["evidence_kind"] = "customer_identity"
            out.append(d)

    for row in conn.execute(
        """SELECT id,company_name,country,target_country,country_validation_status,
                  country_validation_reason,domain,website,discovery_run_id,description
           FROM prospect_candidates
           WHERE crm_customer_id=?
             AND (
               country_validation_status IN ('confirmed','likely')
               OR TRIM(COALESCE(domain,''))<>''
             )
           ORDER BY updated_at DESC,id""",
        (customer_id,),
    ):
        d = dict(row)
        d["evidence_kind"] = "prospect_identity"
        out.append(d)

    for row in conn.execute(
        """SELECT id,name,role,email,phone,whatsapp,source,verify_result,
                  email_mx,is_do_not_send,is_primary,is_fallback
           FROM contacts
           WHERE customer_id=? AND verify_result='通过'
           ORDER BY is_primary DESC,is_fallback DESC,id""",
        (customer_id,),
    ):
        d = dict(row)
        d["evidence_kind"] = "formal_contact"
        out.append(d)

    for row in conn.execute(
        """SELECT pc.id,pc.candidate_id,pc.name,pc.job_title,pc.role_type,
                  pc.email,pc.phone,pc.whatsapp,pc.linkedin,pc.source_type,
                  pc.source_url,pc.verification_status,pc.wa_lookup_status
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE p.crm_customer_id=?
             AND pc.verification_status IN ('verified','accepted')
           ORDER BY pc.is_primary DESC,pc.is_fallback DESC,pc.confidence DESC,pc.id""",
        (customer_id,),
    ):
        d = dict(row)
        d["evidence_kind"] = "prospect_contact"
        out.append(d)
    return out


def _existing_public_directory_evidence(conn, customer_id: str) -> list[dict]:
    return [
        dict(r) for r in conn.execute(
            """SELECT pc.id,pc.candidate_id,pc.name,pc.job_title,pc.email,pc.phone,
                      pc.linkedin,pc.source_type,pc.source_url,pc.verification_status
               FROM prospect_contacts pc
               JOIN prospect_candidates p ON p.id=pc.candidate_id
               WHERE p.crm_customer_id=?
                 AND pc.source_type IN (
                   'public_directory','exhibition_directory','trade_source'
                 )
               ORDER BY pc.updated_at DESC,pc.id""",
            (customer_id,),
        )
    ]


def _linkedin_evidence(conn, customer_id: str) -> list[dict]:
    out = []
    seen = set()
    for row in conn.execute(
        """SELECT pc.id,pc.candidate_id,pc.name,pc.job_title,pc.linkedin,
                  pc.source_type,pc.source_url
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE p.crm_customer_id=? AND TRIM(COALESCE(pc.linkedin,''))<>''
           ORDER BY pc.updated_at DESC,pc.id""",
        (customer_id,),
    ):
        d = dict(row)
        url = str(d.get("linkedin") or "").strip()
        if url and url not in seen:
            seen.add(url)
            out.append(d)
    for row in conn.execute(
        """SELECT id,linkedin_url FROM prospect_candidates
           WHERE crm_customer_id=? AND TRIM(COALESCE(linkedin_url,''))<>''
           ORDER BY updated_at DESC,id""",
        (customer_id,),
    ):
        url = str(row["linkedin_url"] or "").strip()
        if url and url not in seen:
            seen.add(url)
            out.append({
                "candidate_id": row["id"],
                "linkedin": url,
                "source_type": "prospect_candidate",
            })
    return out


def _enabled_directory_providers(conn, provider_type: str) -> list[dict]:
    out = []
    for row in conn.execute(
        """SELECT provider_id,provider_type,display_name,config_json
           FROM discovery_providers
           WHERE provider_type=? AND is_enabled=1 ORDER BY provider_id""",
        (provider_type,),
    ):
        d = dict(row)
        cfg = _json(d.pop("config_json"), {})
        urls = [
            str(x).strip() for x in (cfg.get("directory_urls") or [])
            if str(x).strip()
        ]
        if urls:
            d["directory_urls"] = urls
            out.append(d)
    return out


def _source_plan(conn, gate: dict, ctx: dict, source_id: str) -> dict[str, Any]:
    spec = dict(SOURCE_DEFS[source_id])
    customer_id = gate["customer_id"]
    domain = ctx["domain"]
    plan: dict[str, Any] = {
        "source_id": source_id,
        **spec,
        "available": False,
        "reason": "not_available",
        "action": None,
        "evidence": [],
    }

    if source_id == "known_accepted_source":
        evidence = _known_accepted_evidence(conn, customer_id)
        plan.update(
            available=bool(evidence),
            reason="accepted_evidence_available" if evidence else "no_existing_accepted_evidence",
            action="inspect_existing_accepted_evidence",
            evidence=evidence[:20],
        )
        return plan

    if source_id in {
        "official_website", "contact_page", "team_page", "distributor_page"
    }:
        if not domain:
            plan.update(reason="missing_official_domain")
            return plan
        page_types = {
            "official_website": ["homepage"],
            "contact_page": ["contact", "procurement", "sales"],
            "team_page": ["team", "about"],
            "distributor_page": ["distributor"],
        }[source_id]
        plan.update(
            available=True,
            reason="official_domain_available",
            action="research_official_website",
            domain=domain,
            page_types=page_types,
            batch_key=f"official-site:{domain}",
        )
        return plan

    if source_id == "public_company_directory":
        existing = _existing_public_directory_evidence(conn, customer_id)
        providers = _enabled_directory_providers(conn, "public_directory")
        # Exhibition directories are also bounded public company lists and can
        # be used as secondary company-directory evidence, but preserve their
        # original provenance rather than relabeling them.
        exhibition = _enabled_directory_providers(conn, "exhibition_directory")
        available = bool(existing or providers or exhibition)
        plan.update(
            available=available,
            reason=(
                "public_directory_evidence_or_provider_available"
                if available else "no_public_directory_evidence_or_configured_provider"
            ),
            action="research_public_company_directory",
            evidence=existing[:20],
            providers=(providers + exhibition),
        )
        return plan

    if source_id == "industry_association":
        providers = _enabled_directory_providers(conn, "association_directory")
        plan.update(
            available=bool(providers),
            reason="association_provider_available" if providers else "no_enabled_association_provider",
            action="research_industry_association",
            providers=providers,
        )
        return plan

    if source_id == "whatsapp_registration":
        candidates = PWL.recovery_lookup_candidates(conn, customer_id)
        plan.update(
            available=bool(candidates),
            reason="eligible_official_phone_available" if candidates else "no_safe_wa_lookup_candidate",
            action="lookup_whatsapp_registration",
            candidates=candidates[:20],
        )
        return plan

    if source_id == "linkedin_public":
        evidence = _linkedin_evidence(conn, customer_id)
        plan.update(
            available=bool(evidence),
            reason="public_linkedin_url_available" if evidence else "no_existing_public_linkedin_url",
            action="research_public_linkedin_only",
            evidence=evidence[:20],
            manual_research_allowed=True,
            auto_execute_allowed=False,
            outreach_allowed=False,
        )
        return plan

    if source_id == "provider_retry":
        plan.update(
            available=True,
            reason="scheduled_real_provider_retry",
            action="retry_real_provider",
        )
        return plan

    return plan


def build_plan(conn, task_id: str) -> dict[str, Any]:
    gate = TGS.current_gate(conn, task_id)
    if not gate:
        raise TGS.GateError(f"open gate not found for task: {task_id}")
    policy = GATE_SOURCE_POLICY.get(gate["gate_type"])
    if not policy:
        raise TGS.GateError(f"no recovery source policy for gate: {gate['gate_type']}")
    ctx = _customer_context(conn, gate)
    recovery = TGS.recovery_state(gate)
    sources = [_source_plan(conn, gate, ctx, source_id) for source_id in policy]
    automatic = [
        x for x in sources
        if x.get("available") and x.get("auto_execute_allowed")
    ]
    manual = [
        x for x in sources
        if x.get("manual_research_allowed")
        or (x.get("available") and not x.get("auto_execute_allowed"))
    ]
    return {
        "version": "gate-recovery-plan-v1",
        "task_id": task_id,
        "gate_id": gate["id"],
        "customer_id": gate["customer_id"],
        "customer_name": ctx["customer"].get("name"),
        "gate_type": gate["gate_type"],
        "gate_source": gate["gate_source"],
        "recovery": recovery,
        "official_domain": ctx["domain"] or None,
        "source_order": list(policy),
        "sources": sources,
        "automatic_ready": [x["source_id"] for x in automatic],
        "manual_research": [x["source_id"] for x in manual],
        "can_execute_now": bool(recovery.get("due") and automatic),
        "execution_scope": "evidence_collection_only",
        "advances_attempt": False,
        "resolves_gate": False,
        "creates_outbox": False,
        "outreach_allowed": False,
    }


def preview(
    *, due_only: bool = False, gate_type: str | None = None, limit: int = 200,
) -> dict[str, Any]:
    conn = get_conn()
    try:
        gates = TGS.list_gates(
            conn, status="open", gate_type=gate_type,
            limit=max(1, min(int(limit or 200), 1000)),
        )
        items = []
        for gate in gates:
            recovery = TGS.recovery_state(gate)
            if due_only and not recovery.get("due"):
                continue
            items.append(build_plan(conn, gate["task_id"]))
        return {
            "version": "gate-recovery-plan-v1",
            "due_only": bool(due_only),
            "count": len(items),
            "items": items,
        }
    finally:
        conn.close()
