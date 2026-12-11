"""DS-04 small-volume live source pilot helpers.

Registry sources are concrete acquisition sources. This module keeps the pilot
bounded and source-attributed while reusing the existing exhibition/association
providers and DS-03B identity resolver. It never promotes candidates or creates
outbound work.
"""
from __future__ import annotations

import json
from typing import Any

import prospect_association_provider as PAS
import prospect_exhibition_provider as PEX
import prospect_source_identity_resolver as PSIR
import prospect_oie_packaging_provider as POIE
import prospect_vpa_members_provider as PVPA
import prospect_mpma_directory_provider as PMPMA
import prospect_aipma_directory_provider as PAIPMA
import prospect_abiplast_provider as PABIPLAST
import prospect_polyvia_provider as PPOLYVIA
import prospect_nrk_provider as PNRK
import prospect_unionplast_provider as PUNIONPLAST
import prospect_plexconcil_provider as PPLEX
import prospect_lanjing_maps_provider as PLANJING_MAPS
import prospect_source_prefilter as PSPREF
import prospect_source_roi as PSR
import prospect_source_lifecycle_v3 as LIFE
import prospect_public_source_crawler as CRAWLER

class AutonomousStats(dict):
    """In-process marker; serializes as ordinary existing progress JSON."""

PILOT_SOURCE_RESULT_CAP = 5
PILOT_PREFILTER_POOL_CAP = 12
PREFILTER_VERSION = "buyer-icp-prefilter-v1"
DS04_SOURCE_IDS = (
    "SRC-VN-EXPO-WIRECABLE",
    "SRC-TH-EXPO-PLASTICS-RUBBER",
    "SRC-TH-ASSOC-TBIA",
    "SRC-IN-ASSOC-GSPMA",
)
STAT_COUNTERS = (
    "fetched",
    "identity_extracted",
    "resolved_company_domains",
    "deduped",
    "identity_rejected",
    "researched",
    "qualified",
    "promoted",
    "contactable",
    "funnel_rejected",
    "candidate_created",
    "prefilter_pass",
    "country_reject",
    "supplier_peer_reject",
    "nonbuyer_reject",
    "product_signal_reject",
    "uncertain_pass",
    "source_pool_scanned",
    "source_pool_prefilter_rejected",
    "source_pool_selected",
    "buyer_icp_pass",
    "website_fetch_reject",
)


def _safe_json(raw: Any, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _notes(source: dict) -> dict:
    return _safe_json(source.get("notes"), {})


def _direct_ready(source: dict) -> bool:
    audit = _notes(source).get("ds03a_compatibility") or {}
    return (
        str(audit.get("status") or "") == "compatible"
        and str(source.get("crawl_health") or "") == "healthy"
    )


def _recovery_ready(source: dict) -> bool:
    audit = _notes(source).get("ds03b_recovery") or {}
    return bool(audit.get("pilot_ready")) and str(audit.get("status") or "") == "recovery_compatible"


SPECIALIZED_SOURCE_TYPES = {
    "SRC-VN-ASSOC-VPA":"association", "SRC-MY-ASSOC-MPMA":"association",
    "SRC-IN-ASSOC-AIPMA":"association", "SRC-BR-ASSOC-ABIPLAST":"association",
    "SRC-FR-ASSOC-POLYVIA":"association", "SRC-NL-ASSOC-NRK":"association",
    "SRC-IT-ASSOC-UNIONPLAST":"association", "SRC-IN-TRADE-PLEXCONCIL":"trade",
    "SRC-TH-DIR-OIE-PACKAGING":"public_directory",
    **{sid: "public_directory" for sid in PLANJING_MAPS.MAPS_SOURCE_ID_TO_COUNTRY},
}


def source_readiness(source: dict) -> dict:
    """Same dispatch contract as collector; never change registry or audit flags."""
    st = str(source.get("source_type") or "")
    if not source.get("is_public") or not source.get("source_only") or not source.get("entry_url"):
        return {"ready":False,"reason":"not_public_company_source"}
    if st not in {"association","exhibition","public_directory","trade"}:
        return {"ready":False,"reason":"unsupported_source_type"}
    if SPECIALIZED_SOURCE_TYPES.get(str(source.get("id") or "")) == st:
        return {"ready":True,"reason":"specialized_provider"}
    if _recovery_ready(source):
        return {"ready":True,"reason":"audited_identity_recovery"}
    if _direct_ready(source):
        return {"ready":True,"reason":"audited_direct_provider"}
    return {"ready":False,"reason":"provider_not_ready"}


def enabled_registry_sources(conn, *, source_type: str, country: str) -> list[dict]:
    if source_type not in {"exhibition", "association", "public_directory", "trade"}:
        return []
    rows = conn.execute(
        """SELECT * FROM discovery_source_registry
           WHERE is_enabled=1 AND source_only=1 AND source_type=?
             AND is_public=1 AND lower(COALESCE(country,''))=lower(?)
           ORDER BY
             CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
             CASE quality_tier WHEN 'A' THEN 0 WHEN 'B' THEN 1 ELSE 2 END,
             id""",
        (source_type, country),
    ).fetchall()
    return [dict(row) for row in rows]


def ensure_bucket(stats: dict, source: dict) -> dict:
    source_id = str(source.get("id") or "")
    bucket = stats.setdefault(source_id, {})
    bucket.update({
        "source_id": source_id,
        "source_name": source.get("source_name"),
        "source_type": source.get("source_type"),
        "provider_type": source.get("provider_type"),
        "country": source.get("country"),
        "source_result_cap": PILOT_SOURCE_RESULT_CAP,
    })
    for field in STAT_COUNTERS:
        bucket[field] = int(bucket.get(field) or 0)
    bucket.setdefault("mode", None)
    bucket.setdefault("resolved_domains", [])
    bucket.setdefault("candidate_ids", [])
    bucket.setdefault("errors", [])
    return bucket


def bucket_for_result(stats: dict, result: dict) -> dict | None:
    source_id = str(result.get("source_id") or "")
    if not source_id:
        return None
    bucket = stats.get(source_id)
    return bucket if isinstance(bucket, dict) else None


def bump(stats: dict, result: dict, field: str, amount: int = 1, error: str | None = None) -> None:
    bucket = bucket_for_result(stats, result)
    if bucket is None:
        return
    if field in STAT_COUNTERS:
        bucket[field] = int(bucket.get(field) or 0) + int(amount)
    if error:
        errors = list(bucket.get("errors") or [])
        if error not in errors:
            errors.append(str(error)[:300])
        bucket["errors"] = errors[-12:]


def reorder_by_prefilter(
    results: list[dict], *, target_country: str, product_codes: list[str],
) -> list[dict]:
    """Put clear Buyer-ICP/product passes before uncertain rows; rejects last.

    Web Search rows keep their relative order after the explicit Source rows.
    This is preview-only: counters are updated exactly once later in
    prefilter_result.
    """
    ranked = []
    for index, raw in enumerate(results):
        row = dict(raw)
        if not row.get("source_id"):
            ranked.append((3, index, row))
            continue
        outcome = PSPREF.evaluate(
            row, target_country=target_country, product_codes=product_codes,
        )
        row["source_prefilter_preview"] = outcome
        reason = str(outcome.get("reason_code") or "")
        if outcome.get("decision") == "reject":
            rank = 2
        elif reason in {"buyer_icp_pass", "product_signal_pass"}:
            rank = 0
        else:
            rank = 1
        ranked.append((rank, index, row))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [row for _, _, row in ranked]


def prefilter_result(
    stats: dict, result: dict, *, target_country: str, product_codes: list[str],
) -> dict:
    outcome = result.get("source_prefilter_preview")
    if not isinstance(outcome, dict):
        outcome = PSPREF.evaluate(
            result, target_country=target_country, product_codes=product_codes,
        )
    if bucket_for_result(stats, result) is None:
        return outcome
    if outcome.get("decision") == "reject":
        bump(stats, result, str(outcome.get("reason_code") or "product_signal_reject"))
        bump(stats, result, "funnel_rejected")
    else:
        bump(stats, result, "prefilter_pass")
        if outcome.get("uncertain"):
            bump(stats, result, "uncertain_pass")
    return outcome


def add_candidate(stats: dict, result: dict, candidate_id: str, *, qualified: bool, contactable: bool) -> None:
    bucket = bucket_for_result(stats, result)
    if bucket is None:
        return
    ids = list(bucket.get("candidate_ids") or [])
    if candidate_id not in ids:
        ids.append(candidate_id)
    bucket["candidate_ids"] = ids
    bucket["candidate_created"] = int(bucket.get("candidate_created") or 0) + 1
    if qualified:
        bucket["qualified"] = int(bucket.get("qualified") or 0) + 1
    if contactable:
        bucket["contactable"] = int(bucket.get("contactable") or 0) + 1


def _row_from_resolution(source: dict, resolution: dict, *, country: str, product_codes: list[str]) -> dict:
    resolved = resolution.get("resolution") or {}
    identity = resolution.get("identity") or {}
    provider_type = str(source.get("provider_type") or "")
    import prospect_multisource_v3 as MS
    evidence_type = MS.directory_type(source.get("source_type")) or "association_directory"
    role = resolution.get("site_buyer_role") or {}
    source_context = " ".join(
        x for x in (
            str(identity.get("source_context_text") or "").strip(),
            str(role.get("reason") or "").strip(),
            " ".join(str(v) for v in (role.get("signals") or []) if str(v).strip()),
        ) if x
    )
    return {
        "title": identity.get("company_name") or resolved.get("company_name") or resolved.get("domain"),
        "url": resolved.get("website"),
        "description": json.dumps({
            "verification": resolved.get("evidence") or {},
            "confidence": resolved.get("confidence"),
            "source_identity": identity,
        }, ensure_ascii=False),
        "provider": provider_type,
        "provider_id": source.get("id"),
        "source_id": source.get("id"),
        "source_name": source.get("source_name"),
        "source_type": evidence_type,
        "source_url": source.get("entry_url"),
        "source_company_name": identity.get("company_name"),
        "source_context_text": source_context,
        "email": identity.get("email"),
        "phone": identity.get("phone"),
        "source_company_type": (
            "trader" if str(identity.get("category") or "").casefold() == "trader" else None
        ),
        "source_buyer_fit": (
            (resolution.get("site_buyer_role") or {}).get("fit")
        ),
        "source_buyer_fit_reason": (
            (resolution.get("site_buyer_role") or {}).get("reason")
        ),
        "discovery_path": "source_identity_web_resolution",
        "country": country,
        "product_codes": list(product_codes),
    }


def collect_enabled_source_results(
    conn,
    *,
    source_type: str,
    country: str,
    product_codes: list[str],
    stats: dict,
    direct_discoverer=None,
    recovery_fn=None,
    allowed_source_ids: set[str] | None = None,
) -> list[dict]:
    """Collect at most five company-domain rows per enabled registry source.

    SLO-04 may pass a bounded allow-list to execute the Recovery Planner's
    fair-share source choice. Registry state is never changed.
    """
    sources = enabled_registry_sources(conn, source_type=source_type, country=country)
    if allowed_source_ids is not None:
        allowed = {str(x) for x in allowed_source_ids if str(x)}
        sources = [row for row in sources if str(row.get("id") or "") in allowed]
    out: list[dict] = []
    recovery = recovery_fn or PSIR.recover_source
    if direct_discoverer is None:
        direct_discoverer = PEX.discover if source_type == "exhibition" else PAS.discover

    for source in sources:
        bucket = ensure_bucket(stats, source)
        if isinstance(stats,AutonomousStats):
            readiness=source_readiness(source)
            bucket["readiness"]=readiness
            if not readiness["ready"]:
                bucket["mode"]="not_pilot_ready"
                bucket["lifecycle_skipped"]=True
                bucket["skip_reason"]=readiness["reason"]
                continue
            lifecycle=LIFE.source_state(conn,source["id"],country)
            bucket["lifecycle"]=lifecycle
            if lifecycle["active"]:
                bucket["lifecycle_skipped"]=True
                continue
        try:
            if source_type == "association" and str(source.get("id") or "") == "SRC-VN-ASSOC-VPA":
                bucket["mode"] = "vpa_identity_web_recovery"
                report = PVPA.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                verified = [row for row in (report.get("resolutions") or []) if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")][:PILOT_SOURCE_RESULT_CAP]
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["prefilter_pass"] += len(identities)
                bucket["resolved_company_domains"] += len(verified)
                bucket["source_pool_selected"] += len(verified)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not verified:
                    bucket["errors"].append(str(report.get("status") or "vpa_no_verified_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-MY-ASSOC-MPMA":
                bucket["mode"] = "mpma_profile_buyer_recovery"
                report = PMPMA.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                supplier_peer_reject = sum(
                    1 for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit") == "supplier_peer"
                )
                rejected = max(0, len(identities) - len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["supplier_peer_reject"] += supplier_peer_reject
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "mpma_no_buyer_ready_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-IN-ASSOC-AIPMA":
                bucket["mode"] = "aipma_directory_buyer_recovery"
                report = PAIPMA.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [row for row in all_resolutions
                            if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")]
                buyer_ready = [row for row in verified
                               if (row.get("site_buyer_role") or {}).get("fit")
                               in {"target_buyer","distributor_buyer","mixed_peer_buyer"}][:PILOT_SOURCE_RESULT_CAP]
                supplier_peer_reject = sum(1 for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit") == "supplier_peer")
                rejected=max(0,len(identities)-len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["supplier_peer_reject"] += supplier_peer_reject
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain=str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "aipma_no_buyer_ready_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-BR-ASSOC-ABIPLAST":
                bucket["mode"] = "abiplast_structured_buyer_recovery"
                report = PABIPLAST.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer","distributor_buyer","mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                supplier_peer_reject = sum(
                    1 for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit") == "supplier_peer"
                )
                rejected = max(0, len(identities) - len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["supplier_peer_reject"] += supplier_peer_reject
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "abiplast_no_buyer_ready_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-FR-ASSOC-POLYVIA":
                bucket["mode"] = "polyvia_profile_buyer_recovery"
                report = PPOLYVIA.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer","distributor_buyer","mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                rejected = max(0, len(identities) - len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "polyvia_no_buyer_ready_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-NL-ASSOC-NRK":
                bucket["mode"] = "nrk_member_verified_buyer_recovery"
                report = PNRK.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer","distributor_buyer","mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                rejected = max(0, len(identities) - len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "nrk_no_buyer_ready_domain"))
                continue

            if source_type == "association" and str(source.get("id") or "") == "SRC-IT-ASSOC-UNIONPLAST":
                bucket["mode"] = "unionplast_transformer_profile_recovery"
                report = PUNIONPLAST.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer","distributor_buyer","mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                rejected = max(0, len(identities) - len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "unionplast_no_buyer_ready_domain"))
                continue

            if source_type == "trade" and str(source.get("id") or "") == "SRC-IN-TRADE-PLEXCONCIL":
                bucket["mode"] = "plexconcil_application_buyer_recovery"
                report = PPLEX.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [row for row in all_resolutions
                            if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")]
                buyer_ready = [row for row in verified
                               if (row.get("site_buyer_role") or {}).get("fit")
                               in {"target_buyer","distributor_buyer","mixed_peer_buyer"}][:PILOT_SOURCE_RESULT_CAP]
                supplier_peer_reject = sum(1 for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit") == "supplier_peer")
                rejected=max(0,len(identities)-len(buyer_ready))
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += rejected
                bucket["funnel_rejected"] += rejected
                bucket["supplier_peer_reject"] += supplier_peer_reject
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain=str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "plexconcil_no_buyer_ready_domain"))
                continue

            # DS-09-01 OIE has its own identity recovery even though the legacy
            # registry row has no ds03b_recovery marker. Run it before the
            # generic DS-03B readiness gate.
            if source_type == "public_directory" and str(source.get("id") or "").startswith("SRC-LANJING-MAPS-"):
                bucket["mode"] = "lanjing_google_maps_places"
                report = PLANJING_MAPS.recover_source(
                    source,
                    identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor": (bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats, AutonomousStats) else {}),
                )
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"] = report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed") or str(report.get("fetch_status") or report.get("status") or "") == "fetch_failed":
                    bucket["scan_failed"] = True
                identities = list(report.get("identities") or [])
                all_resolutions = list(report.get("resolutions") or [])
                verified = [
                    row for row in all_resolutions
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ]
                buyer_ready = [
                    row for row in verified
                    if (row.get("site_buyer_role") or {}).get("fit")
                    in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}
                ][:PILOT_SOURCE_RESULT_CAP]
                scanned_n = int(report.get("scanned_count") or len(identities))
                filtered_n = int(report.get("filtered_out") or 0)
                bucket["fetched"] += scanned_n
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += scanned_n
                bucket["resolved_company_domains"] += len(verified)
                bucket["prefilter_pass"] += len(buyer_ready)
                bucket["source_pool_prefilter_rejected"] += filtered_n
                bucket["funnel_rejected"] += filtered_n
                bucket["source_pool_selected"] += len(buyer_ready)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                for row in buyer_ready:
                    out.append(_row_from_resolution(source, row, country=country, product_codes=product_codes))
                if not buyer_ready:
                    bucket["errors"].append(str(report.get("status") or "lanjing_maps_no_buyer_ready_domain"))
                continue

            if source_type == "public_directory" and str(source.get("id") or "") == "SRC-TH-DIR-OIE-PACKAGING":
                bucket["mode"] = "oie_identity_web_recovery"
                report = POIE.recover_source(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if str(report.get("fetch_status") or report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                verified = [row for row in (report.get("resolutions") or []) if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")][:PILOT_SOURCE_RESULT_CAP]
                bucket["fetched"] += int(report.get("scanned_count") or len(identities))
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += int(report.get("scanned_count") or len(identities))
                bucket["prefilter_pass"] += len(identities)
                bucket["resolved_company_domains"] += len(verified)
                bucket["source_pool_selected"] += len(verified)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                    out.append(_row_from_resolution(source,row,country=country,product_codes=product_codes))
                if not verified:
                    bucket["errors"].append(str(report.get("status") or "oie_no_verified_domain"))
                continue

            if _recovery_ready(source):
                bucket["mode"] = "identity_web_recovery"
                report = recovery(source, identity_limit=PILOT_SOURCE_RESULT_CAP,
                    **({"scan_cursor":(bucket.get("lifecycle") or {}).get("scan_cursor") or {}} if isinstance(stats,AutonomousStats) and recovery_fn is None else {}))
                if report.get("scan_cursor") is not None:
                    bucket["scan_cursor"]=report["scan_cursor"]
                if str(report.get("status") or "")=="fetch_failed":
                    bucket["scan_failed"]=True
                identities = list(report.get("identities") or [])
                verified = [
                    row for row in (report.get("resolutions") or [])
                    if row.get("status") == "verified" and (row.get("resolution") or {}).get("website")
                ][:PILOT_SOURCE_RESULT_CAP]
                bucket["fetched"] += len(identities)
                bucket["identity_extracted"] += len(identities)
                bucket["source_pool_scanned"] += len(identities)
                bucket["resolved_company_domains"] += len(verified)
                bucket["source_pool_selected"] += len(verified)
                for row in verified:
                    domain = str((row.get("resolution") or {}).get("domain") or "")
                    if domain and domain not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(domain)
                    out.append(_row_from_resolution(
                        source, row, country=country, product_codes=product_codes
                    ))
                if report.get("error"):
                    bucket["errors"].append(str(report["error"])[:300])
                if report.get("scan_failed"):
                    bucket["scan_failed"]=True
                if not verified:
                    bucket["errors"].append(str(report.get("status") or "recovery_no_verified_domain"))
                continue

            if _direct_ready(source):
                bucket["mode"] = "direct_provider_prefilter_pool"
                if isinstance(stats,AutonomousStats) and direct_discoverer in {PAS.discover,PEX.discover}:
                    crawl=CRAWLER.crawl(directory_urls=[source["entry_url"]],country=country,
                        product_codes=product_codes,provider_id=source["id"],
                        source_type=source.get("provider_type") or "association_directory",
                        limit=PILOT_SOURCE_RESULT_CAP,
                        scan_cursor=(bucket.get("lifecycle") or {}).get("scan_cursor") or {})
                    rows=crawl["rows"]
                    diag=crawl["diagnostics"]
                    bucket["scan_cursor"]=diag.get("scan_cursor")
                    bucket["scan_failed"]=bool(diag.get("directory_pages_failed") or diag.get("internal_profiles_failed"))
                    bucket["errors"].extend(str(x.get("error"))[:300] for x in diag.get("errors",[]))
                else:
                    rows = list(direct_discoverer(
                        directory_urls=[source["entry_url"]],
                        country=country,
                        product_codes=product_codes,
                        limit=PILOT_PREFILTER_POOL_CAP,
                    ) or [])[:PILOT_PREFILTER_POOL_CAP]
                bucket["source_pool_scanned"] += len(rows)
                bucket["fetched"] += len(rows)
                bucket["identity_extracted"] += len(rows)
                bucket["resolved_company_domains"] += len(rows)
                for scanned in rows:
                    scanned_url = str(scanned.get("url") or "")
                    if scanned_url and scanned_url not in bucket["resolved_domains"]:
                        bucket["resolved_domains"].append(scanned_url)
                if not rows:
                    bucket["errors"].append("direct_provider_no_rows")

                ranked: list[tuple[int, int, dict, dict]] = []
                for index, row in enumerate(rows):
                    item = dict(row)
                    item.update({
                        "provider_id": source["id"],
                        "source_id": source["id"],
                        "source_name": source["source_name"],
                        "source_url": source["entry_url"],
                        "source_type": __import__("prospect_multisource_v3").directory_type(source_type),
                    })
                    preview = PSPREF.evaluate(
                        item, target_country=country, product_codes=product_codes,
                    )
                    item["source_prefilter_preview"] = preview
                    reason = str(preview.get("reason_code") or "")
                    if preview.get("decision") == "reject":
                        bucket["source_pool_prefilter_rejected"] += 1
                        bucket["funnel_rejected"] += 1
                        if reason in STAT_COUNTERS:
                            bucket[reason] += 1
                        rank = 2
                    elif reason in {"buyer_icp_pass", "product_signal_pass"}:
                        rank = 0
                    else:
                        rank = 1
                    ranked.append((rank, index, item, preview))

                ranked.sort(key=lambda item: (item[0], item[1]))
                selected = [
                    item for rank, _, item, _ in ranked
                    if rank < 2
                ][:PILOT_SOURCE_RESULT_CAP]
                bucket["source_pool_selected"] += len(selected)
                for item in selected:
                    out.append(item)
                continue

            bucket["mode"] = "not_pilot_ready"
            bucket["errors"].append("enabled_source_not_pilot_ready")
        except Exception as exc:
            bucket["scan_failed"]=True
            bucket["errors"].append(f"{type(exc).__name__}: {exc}"[:300])
            continue
    return out


def _contactable(conn, candidate_id: str, candidate: dict) -> bool:
    if candidate.get("email") or candidate.get("phone"):
        return True
    return bool(conn.execute(
        """SELECT 1 FROM prospect_contacts
           WHERE candidate_id=? AND verification_status<>'rejected'
             AND (COALESCE(email,'')<>'' OR COALESCE(phone,'')<>'' OR COALESCE(whatsapp,'')<>'')
           LIMIT 1""",
        (candidate_id,),
    ).fetchone())


def read_model(conn, *, run_id: str = "") -> dict:
    where = ["created_by='ds04_pilot'"]
    args: list[Any] = []
    if run_id:
        where.append("id=?")
        args.append(run_id)
    runs = [
        dict(row) for row in conn.execute(
            "SELECT * FROM discovery_runs WHERE " + " AND ".join(where)
            + " ORDER BY started_at DESC,id DESC LIMIT 50",
            args,
        )
    ]
    run_items = []
    aggregate: dict[str, dict] = {}
    for run in runs:
        progress = _safe_json(run.get("progress_json"), {})
        raw_stats = progress.get("source_pilot_stats") or {}
        source_items = []
        for source_id, raw in raw_stats.items():
            item = dict(raw or {})
            ids = [str(x) for x in item.get("candidate_ids") or [] if x]
            candidates = []
            if ids:
                placeholders = ",".join("?" for _ in ids)
                candidates = [
                    dict(row) for row in conn.execute(
                        f"SELECT * FROM prospect_candidates WHERE id IN ({placeholders})", ids
                    )
                ]
            item["promoted"] = sum(
                1 for c in candidates
                if c.get("crm_customer_id") or c.get("discovery_status") == "promoted_to_crm"
            )
            item["contactable"] = sum(
                1 for c in candidates if _contactable(conn, c["id"], c)
            )
            try:
                roi = PSR.calculate(conn, provider=source_id)
                item["source_roi"] = {
                    "status": roi.get("status"),
                    "decision_ready": roi.get("decision_ready"),
                    "totals": roi.get("totals"),
                }
            except Exception as exc:
                item["source_roi"] = {"status": "unavailable", "error": str(exc)[:200]}
            source_items.append(item)

            agg = aggregate.setdefault(source_id, {
                "source_id": source_id,
                "source_name": item.get("source_name"),
                "source_type": item.get("source_type"),
                "country": item.get("country"),
                **{field: 0 for field in STAT_COUNTERS},
                "errors": [],
            })
            for field in STAT_COUNTERS:
                agg[field] += int(item.get(field) or 0)
            agg["errors"] = list(dict.fromkeys([
                *agg.get("errors", []), *(item.get("errors") or [])
            ]))[-12:]

        run_items.append({
            "run_id": run["id"],
            "status": run.get("status"),
            "country_scope": _safe_json(run.get("country_scope"), []),
            "product_scope": _safe_json(run.get("product_scope"), []),
            "started_at": run.get("started_at"),
            "completed_at": run.get("completed_at"),
            "sources": source_items,
        })
    return {
        "version": "ds04-source-pilot-v2",
        "prefilter_version": PREFILTER_VERSION,
        "source_cap": PILOT_SOURCE_RESULT_CAP,
        "enabled_source_ids": [
            row["id"] for row in conn.execute(
                "SELECT id FROM discovery_source_registry WHERE is_enabled=1 ORDER BY id"
            )
        ],
        "runs": run_items,
        "aggregate": list(aggregate.values()),
        "safety": {
            "auto_first_touch": False,
            "auto_outbox": False,
            "source_threshold_override": False,
            "web_search_fallback_preserved": True,
            "buyer_icp_prefilter": True,
            "prefilter_low_cost_metadata_only": True,
            "uncertain_passes_to_research": True,
        },
    }
