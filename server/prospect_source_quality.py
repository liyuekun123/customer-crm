"""DS-05 Source Quality Dashboard read model.

This module turns DS-04 pilot telemetry into a source-level operational funnel.
It is read-only and advisory: no source enable/disable, promotion, customer,
task, or outbound mutation is performed here.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from db import now_str
import prospect_source_pilot as PILOT
import prospect_source_lifecycle_v3 as LIFE

VERSION = "ds05-source-quality-v1"
EARLY_DISCOVERED_THRESHOLD = 10
EARLY_QUALITY_VERSION = "early-source-quality-v1"
EARLY_GRADE_A_MIN = 80.0
EARLY_GRADE_B_MIN = 65.0
VALID_BUYER_FITS = {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}


def _safe_json(raw: Any, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _n(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(max(0.0, min(1.0, float(num) / float(den))), 4)


def _contactable(conn, candidate: dict) -> bool:
    if candidate.get("email") or candidate.get("phone"):
        return True
    return bool(conn.execute(
        """SELECT 1 FROM prospect_contacts
           WHERE candidate_id=? AND verification_status<>'rejected'
             AND (
               COALESCE(email,'')<>'' OR COALESCE(phone,'')<>'' OR COALESCE(whatsapp,'')<>''
             )
           LIMIT 1""",
        (candidate["id"],),
    ).fetchone())


def _candidate_metrics(conn, ids: list[str]) -> dict:
    unique_ids = list(dict.fromkeys(str(x) for x in ids if x))
    if not unique_ids:
        return {
            "buyer_icp": 0,
            "product_evidence": 0,
            "contactable": 0,
            "qualified_current": 0,
            "promoted": 0,
            "candidate_ids": [],
        }

    placeholders = ",".join("?" for _ in unique_ids)
    candidates = [
        dict(row) for row in conn.execute(
            f"""SELECT id,buyer_fit,email,phone,discovery_status,crm_customer_id
                FROM prospect_candidates WHERE id IN ({placeholders})""",
            unique_ids,
        )
    ]
    existing_ids = [c["id"] for c in candidates]
    buyer_icp = 0
    product_evidence = 0
    contactable = 0
    qualified_current = 0
    promoted = 0

    for candidate in candidates:
        cid = candidate["id"]
        audited_icp = bool(conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='candidate_signal'
                 AND source_title='Audited Source Buyer ICP'
               LIMIT 1""",
            (cid,),
        ).fetchone())
        if str(candidate.get("buyer_fit") or "") in VALID_BUYER_FITS or audited_icp:
            buyer_icp += 1

        has_product_match = bool(conn.execute(
            "SELECT 1 FROM prospect_product_matches WHERE candidate_id=? LIMIT 1",
            (cid,),
        ).fetchone())
        has_category_opportunity = bool(conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND evidence_type='category_opportunity' LIMIT 1""",
            (cid,),
        ).fetchone())
        if has_product_match or has_category_opportunity:
            product_evidence += 1

        if _contactable(conn, candidate):
            contactable += 1

        status = str(candidate.get("discovery_status") or "")
        if status in {"qualified", "promoted_to_crm"} or candidate.get("crm_customer_id"):
            qualified_current += 1
        if status == "promoted_to_crm" or candidate.get("crm_customer_id"):
            promoted += 1

    return {
        "buyer_icp": buyer_icp,
        "product_evidence": product_evidence,
        "contactable": contactable,
        "qualified_current": qualified_current,
        "promoted": promoted,
        "candidate_ids": existing_ids,
    }


def _normalized_run(raw: dict) -> dict:
    scanned_raw = _n(raw.get("source_pool_scanned"))
    fetched = _n(raw.get("fetched"))
    identity = _n(raw.get("identity_extracted"))
    resolved_raw = _n(raw.get("resolved_company_domains"))
    selected = _n(raw.get("source_pool_selected"))
    explicit_prefilter_pass = _n(raw.get("prefilter_pass"))
    prefilter_reject = _n(raw.get("source_pool_prefilter_rejected"))

    named_reject = sum(_n(raw.get(k)) for k in (
        "country_reject", "supplier_peer_reject", "nonbuyer_reject", "product_signal_reject"
    ))
    scanned = scanned_raw or max(fetched, identity, resolved_raw)

    if scanned_raw > 0:
        # DS-04B direct-source pool: selected is the bounded post-prefilter set.
        # Recovery sources also use selected for verified official websites.
        prefilter_pass = selected
        resolved = min(resolved_raw or selected, selected) if selected else 0
    else:
        # Legacy runs did not expose source_pool_scanned/selected. If DS-04B
        # counters exist, use explicit pass; otherwise treat resolved domains as
        # an unfiltered pass so the historical funnel remains readable.
        instrumented_prefilter = bool(explicit_prefilter_pass or prefilter_reject or named_reject)
        prefilter_pass = explicit_prefilter_pass if instrumented_prefilter else resolved_raw
        resolved = min(resolved_raw, prefilter_pass) if instrumented_prefilter else resolved_raw

    researched = min(_n(raw.get("researched")), resolved) if resolved else 0
    # These three provider branches explicitly recorded the same disjoint
    # funnel: selected identities -> verified domains -> buyer-ready rows.
    # Reconstruct only if the original counters satisfy that exact invariant.
    unresolved=buyer_gate=0
    if (raw.get("mode") in {"nrk_member_verified_buyer_recovery",
                           "unionplast_transformer_profile_recovery",
                           "polyvia_profile_buyer_recovery"}
            and 0<=selected<=resolved_raw<=identity
            and prefilter_reject==identity-selected
            and _n(raw.get("funnel_rejected"))>=prefilter_reject):
        unresolved=identity-resolved_raw
        buyer_gate=resolved_raw-selected
    return {
        "scanned": scanned,
        "prefilter_pass": min(prefilter_pass, scanned) if scanned else prefilter_pass,
        "resolved": resolved,
        "researched": researched,
        "buyer_icp_pass_raw": _n(raw.get("buyer_icp_pass")),
        "candidate_created": _n(raw.get("candidate_created")),
        "qualified_raw": _n(raw.get("qualified")),
        "losses": {
            "country_reject": _n(raw.get("country_reject")),
            "supplier_peer_reject": _n(raw.get("supplier_peer_reject")),
            "nonbuyer_reject": _n(raw.get("nonbuyer_reject")),
            "product_signal_reject": _n(raw.get("product_signal_reject")),
            "duplicate": _n(raw.get("deduped")),
            "identity_reject": _n(raw.get("identity_rejected")),
            "website_fetch_reject":_n(raw.get("website_fetch_reject")),
            "source_identity_unresolved":unresolved,
            "source_buyer_gate_reject":buyer_gate,
            "funnel_rejected": _n(raw.get("funnel_rejected")),
        },
    }


def _early_quality(funnel: dict, losses: dict) -> dict:
    identity_pass = _rate(funnel["resolved"], funnel["scanned"])
    icp_pass = _rate(funnel["buyer_icp"], funnel["researched"])
    product_evidence = _rate(funnel["product_evidence"], funnel["researched"])
    contactability = _rate(funnel["contactable"], funnel["candidate_created"])
    dedup_yield = _rate(
        max(0, funnel["resolved"] - losses["duplicate"]),
        funnel["resolved"],
    )
    components = {
        "identity_pass": identity_pass,
        "buyer_icp_pass": icp_pass,
        "product_application_evidence": product_evidence,
        "contactability": contactability,
        "dedup_yield": dedup_yield,
    }
    weighted = (
        0.30 * float(identity_pass or 0)
        + 0.25 * float(icp_pass or 0)
        + 0.20 * float(product_evidence or 0)
        + 0.15 * float(contactability or 0)
        + 0.10 * float(dedup_yield or 0)
    )
    score = round(weighted * 100, 1)
    comparable = funnel["candidate_created"] >= EARLY_DISCOVERED_THRESHOLD
    if not comparable:
        grade = "insufficient_data"
    elif score >= EARLY_GRADE_A_MIN:
        grade = "A"
    elif score >= EARLY_GRADE_B_MIN:
        grade = "B"
    else:
        grade = "C"
    return {
        "version": EARLY_QUALITY_VERSION,
        "score": score,
        "grade": grade,
        "display_grade": "insufficient data" if grade == "insufficient_data" else grade,
        "status": "graded" if comparable else "insufficient_data",
        "advisory": "ranking_only",
        "ranking_only": True,
        "decision_ready": False,
        "threshold": {
            "discovered": {
                "actual": funnel["candidate_created"],
                "required": EARLY_DISCOVERED_THRESHOLD,
            }
        },
        "components": components,
        "weights": {
            "identity_pass": 0.30,
            "buyer_icp_pass": 0.25,
            "product_application_evidence": 0.20,
            "contactability": 0.15,
            "dedup_yield": 0.10,
        },
    }


def _explanation(source_name: str, funnel: dict, losses: dict) -> str:
    parts = [
        f"{source_name}：累计扫描记录 {funnel['scanned']} 次（含重复）",
        f"预筛入围 {funnel['prefilter_pass']} 家",
        f"官网/域名可用 {funnel['resolved']} 家",
        f"完成 research {funnel['researched']} 家",
        f"Buyer ICP {funnel['buyer_icp']} 家",
        f"形成候选 {funnel['candidate_created']} 家",
        f"可联系 {funnel['contactable']} 家",
        f"qualified {funnel['qualified']} 家",
        f"promoted {funnel['promoted']} 家",
    ]
    loss_labels = (
        ("country_reject", "国家不匹配"),
        ("supplier_peer_reject", "同行供应商"),
        ("nonbuyer_reject", "非买家"),
        ("product_signal_reject", "产品/应用不相关"),
        ("duplicate", "重复/已存在"),
        ("identity_reject", "主体/平台异常"),
        ("website_fetch_reject","企业官网抓取失败"),
        ("source_identity_unresolved","来源身份未核实"),
        ("source_buyer_gate_reject","来源买家角色未通过"),
        ("other_reject", "历史原因未细分"),
    )
    visible_losses = [
        f"{label} {losses[key]}"
        for key, label in loss_labels
        if _n(losses.get(key)) > 0
    ]
    sentence = " → ".join(parts) + "。"
    if visible_losses:
        sentence += " 主要损耗：" + "、".join(visible_losses) + "。"
    if funnel["promoted"] == 0:
        sentence += " 当前没有 promoted，因此不会增加 CRM 客户数量。"
    return sentence


def build_dashboard(conn, *, source_health_model=None) -> dict:
    registry = {
        str(row["id"]): dict(row)
        for row in conn.execute(
            """SELECT * FROM discovery_source_registry
               WHERE is_enabled=1 ORDER BY id"""
        )
    }
    source_ids = tuple(registry)
    from database_access import sql_for
    raw_runs = [
        dict(row) for row in conn.execute(
            sql_for(
                conn,
                sqlite="""SELECT id,country_scope,product_scope,started_at,completed_at,status,progress_json
                   FROM discovery_runs
                   WHERE json_valid(progress_json)
                     AND json_type(progress_json,'$.source_pilot_stats') IS NOT NULL
                   ORDER BY COALESCE(completed_at,started_at),id""",
                pg="""SELECT id,country_scope,product_scope,started_at,completed_at,status,progress_json
                   FROM discovery_runs
                   WHERE pg_input_is_valid(progress_json,'jsonb')
                     AND (progress_json::jsonb->'source_pilot_stats') IS NOT NULL
                     AND jsonb_typeof(progress_json::jsonb->'source_pilot_stats')<>'null'
                   ORDER BY COALESCE(completed_at,started_at),id""",
            )
        )
    ]
    # SLO-04 Daily Acquisition runs count only when they actually consumed
    # registry Source rows. Legacy Web Search-only DA runs remain excluded.
    runs = []
    for run in raw_runs:
        progress = _safe_json(run.get("progress_json"), {})
        stats = progress.get("source_pilot_stats") or {}
        if isinstance(stats, dict) and any(source_id in source_ids for source_id in stats):
            runs.append(run)

    accum: dict[str, dict] = {}
    source_candidate_ids: dict[str, list[str]] = defaultdict(list)
    domains_by_source=defaultdict(set)
    total_domains=set()
    health_by_source={str(row["source_id"]):row for row in
                      (source_health_model or {}).get("sources",[])}

    for source_id in source_ids:
        reg = registry.get(source_id, {})
        accum[source_id] = {
            "source_id": source_id,
            "source_name": reg.get("source_name") or source_id,
            "source_type": reg.get("source_type"),
            "country": reg.get("country"),
            "enabled": bool(reg.get("is_enabled")),
            "crawl_health": reg.get("crawl_health") or "unknown",
            "last_success_at": reg.get("last_success_at"),
            "last_checked_at": reg.get("last_checked_at"),
            "last_error": reg.get("last_error"),
            "run_count": 0,
            "recorded_runs":0,
            "skipped_runs":0,
            "historical_failure_count":0,
            "readiness":PILOT.source_readiness(reg),
            "last_attempt":None,
            "last_failure":None,
            "current_errors":[],
            "current_signals":[],
            "funnel": {
                "scanned": 0,
                "prefilter_pass": 0,
                "resolved": 0,
                "researched": 0,
                "buyer_icp": 0,
                "product_evidence": 0,
                "candidate_created": 0,
                "contactable": 0,
                "qualified": 0,
                "promoted": 0,
            },
            "losses": {
                "country_reject": 0,
                "supplier_peer_reject": 0,
                "nonbuyer_reject": 0,
                "product_signal_reject": 0,
                "duplicate": 0,
                "identity_reject": 0,
                "website_fetch_reject":0,
                "source_identity_unresolved":0,
                "source_buyer_gate_reject":0,
                "funnel_rejected": 0,
                "other_reject": 0,
            },
            "raw_buyer_icp_pass": 0,
            "raw_qualified": 0,
            "recent_runs": [],
            "errors": [],
        }

    for run in runs:
        progress = _safe_json(run.get("progress_json"), {})
        stats = progress.get("source_pilot_stats") or {}
        if not isinstance(stats, dict):
            continue
        for source_id, raw in stats.items():
            if source_id not in accum or not isinstance(raw, dict):
                continue
            out = accum[source_id]
            kind=LIFE.attempt_kind(raw)
            out["recorded_runs"]+=1
            if kind=="skipped":
                out["skipped_runs"]+=1
                continue
            norm = _normalized_run(raw)
            out["run_count"] += 1
            observed=LIFE.observed_domains(raw.get("resolved_domains"))
            domains_by_source[source_id].update(observed)
            total_domains.update(observed)
            # Only completed source attempts establish the current state.
            if run.get("status")=="completed":
                errors=[str(x)[:240] for x in raw.get("errors") or [] if str(x).strip()]
                signals=[x for x in errors if x in LIFE.NON_FAILURE_SIGNALS]
                failures=[x for x in errors if x not in LIFE.NON_FAILURE_SIGNALS]
                if kind=="error" and not failures:failures=["scan_failed"]
                at=run.get("completed_at") or run.get("started_at")
                out["last_attempt"]={"run_id":run["id"],"at":at,"kind":kind,
                                     "errors":failures,"signals":signals}
                out["current_errors"]=failures
                out["current_signals"]=signals
                if kind=="error":
                    out["historical_failure_count"]+=1
                    out["last_failure"]={"run_id":run["id"],"at":at,"errors":failures}
            for key in ("scanned", "prefilter_pass", "resolved", "researched", "candidate_created"):
                out["funnel"][key] += _n(norm.get(key))
            out["raw_buyer_icp_pass"] += _n(norm.get("buyer_icp_pass_raw"))
            out["raw_qualified"] += _n(norm.get("qualified_raw"))
            for key in (
                "country_reject", "supplier_peer_reject", "nonbuyer_reject",
                "product_signal_reject", "duplicate", "identity_reject", "website_fetch_reject",
                "source_identity_unresolved", "source_buyer_gate_reject", "funnel_rejected",
            ):
                out["losses"][key] += _n(norm["losses"].get(key))
            for candidate_id in raw.get("candidate_ids") or []:
                if candidate_id not in source_candidate_ids[source_id]:
                    source_candidate_ids[source_id].append(str(candidate_id))
            for error in raw.get("errors") or []:
                e = str(error)[:240]
                if e and e not in out["errors"]:
                    out["errors"].append(e)
            out["recent_runs"].append({
                "run_id": run["id"],
                "started_at": run.get("started_at"),
                "status": run.get("status"),
                "attempt_kind":kind,
                "errors":[str(x)[:240] for x in raw.get("errors") or []],
                "scanned": norm["scanned"],
                "prefilter_pass": norm["prefilter_pass"],
                "resolved": norm["resolved"],
                "researched": norm["researched"],
                "candidate_created": norm["candidate_created"],
                "losses": {
                    k: norm["losses"][k]
                    for k in (
                        "country_reject", "supplier_peer_reject", "nonbuyer_reject",
                        "product_signal_reject", "duplicate", "identity_reject", "website_fetch_reject",
                        "source_identity_unresolved", "source_buyer_gate_reject",
                    )
                },
            })

    sources = []
    totals = {
        "sources": len(source_ids),
        "enabled_sources": 0,
        "discovery_runs": len(runs),
        "source_runs": 0,
        "skipped_runs":0,
        "ready_sources":0,
        "unique_observed_domains":len(total_domains),
        "scanned": 0,
        "prefilter_pass": 0,
        "resolved": 0,
        "researched": 0,
        "buyer_icp": 0,
        "product_evidence": 0,
        "candidate_created": 0,
        "contactable": 0,
        "qualified": 0,
        "promoted": 0,
    }

    for source_id in source_ids:
        out = accum[source_id]
        current = _candidate_metrics(conn, source_candidate_ids[source_id])
        funnel = out["funnel"]
        raw_buyer_icp_pass = out.pop("raw_buyer_icp_pass")
        # Production quality must count real persisted candidates, not transient
        # research-stage passes that may later dedupe or fail candidate creation.
        funnel["buyer_icp"] = current["buyer_icp"]
        out["operational_passes"] = {
            "buyer_icp": raw_buyer_icp_pass,
        }
        funnel["product_evidence"] = current["product_evidence"]
        funnel["contactable"] = current["contactable"]
        funnel["qualified"] = max(out.pop("raw_qualified"), current["qualified_current"])
        funnel["promoted"] = current["promoted"]

        losses = out["losses"]
        named_funnel_rejects = sum(losses[k] for k in (
            "country_reject", "supplier_peer_reject", "nonbuyer_reject", "product_signal_reject",
            "website_fetch_reject","source_identity_unresolved","source_buyer_gate_reject"
        ))
        losses["other_reject"] = max(0, losses["funnel_rejected"] - named_funnel_rejects)

        rates = {
            "prefilter_pass_rate": _rate(funnel["prefilter_pass"], funnel["scanned"]),
            "identity_pass_rate": _rate(funnel["resolved"], funnel["scanned"]),
            "unique_company_rate": _rate(
                max(0, funnel["resolved"] - losses["duplicate"]),
                funnel["resolved"],
            ),
            "buyer_icp_pass_rate": _rate(funnel["buyer_icp"], funnel["researched"]),
            "product_application_rate": _rate(funnel["product_evidence"], funnel["researched"]),
            "contactable_rate": _rate(funnel["contactable"], funnel["candidate_created"]),
            "qualified_rate": _rate(funnel["qualified"], funnel["candidate_created"]),
            "promotion_rate": _rate(funnel["promoted"], funnel["candidate_created"]),
            "source_false_positive_rate": _rate(
                losses["identity_reject"]
                + losses["supplier_peer_reject"]
                + losses["nonbuyer_reject"]
                + losses["product_signal_reject"],
                funnel["scanned"],
            ),
        }
        out["rates"] = rates
        out["early_quality"] = _early_quality(funnel, losses)
        out["explanation"] = _explanation(out["source_name"], funnel, losses)
        out["candidate_ids"] = current["candidate_ids"]
        out["recent_runs"] = list(reversed(out["recent_runs"][-5:]))
        out["historical_signals"] = out["errors"][-8:]
        # Keep legacy errors as current failures, not sticky historical warnings.
        out["errors"]=out["current_errors"]
        out["unique_observed_domains"]=len(domains_by_source[source_id])
        out["domain_count_scope"]="recorded_resolved_domains_lower_bound"
        out["registry_crawl_health"]=out["crawl_health"]
        operational=health_by_source.get(source_id)
        if operational:
            out["operational_health"]=operational
            out["crawl_health"]=operational["status"]
        else:
            kind=(out["last_attempt"] or {}).get("kind")
            out["crawl_health"]=("not_ready" if not out["readiness"]["ready"] else
                "healthy" if kind in {"productive","success"} else kind or "unobserved")
        sources.append(out)

        totals["enabled_sources"] += 1 if out["enabled"] else 0
        totals["source_runs"] += out["run_count"]
        totals["skipped_runs"]+=out["skipped_runs"]
        totals["ready_sources"]+=int(out["readiness"]["ready"])
        for key in (
            "scanned", "prefilter_pass", "resolved", "researched", "buyer_icp",
            "product_evidence", "candidate_created", "contactable", "qualified", "promoted",
        ):
            totals[key] += funnel[key]

    sources.sort(
        key=lambda row: (
            0 if row["enabled"] else 1,
            -float((row.get("early_quality") or {}).get("score") or 0),
            row["source_name"],
        )
    )
    for rank, row in enumerate(sources, start=1):
        row["early_quality"]["rank"] = rank
    return {
        "version": VERSION,
        "generated_at": now_str(),
        "sample_basis": "Enabled Source Registry + historical DS-04/DS-09 + SLO-04/V3 actual source attempts",
        "scan_count_scope":"cumulative_pool_observations_including_repeats",
        "domain_count_scope":"distinct_recorded_resolved_domains_lower_bound",
        "commercial_feedback_api":"/api/discovery/commercial-feedback-v3",
        "acquisition_health_api":"/api/acquisition/health-v3",
        "totals": totals,
        "sources": sources,
        "safety": {
            "read_only": True,
            "advisory_only": True,
            "early_quality_ranking_only": True,
            "auto_enable_disable": False,
            "auto_allocation": False,
            "qualified_threshold_override": False,
            "promotion_side_effects": False,
            "outbound_side_effects": False,
        },
    }
