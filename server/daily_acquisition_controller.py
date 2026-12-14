"""DA-03/DA-05 bounded Daily Acquisition controller.

Exactly one acquisition lane may execute per Orchestrator cycle. This module can:
- start one persisted, deficit-bounded Discovery Run;
- research existing Prospect contacts/evidence only;
- promote Guard-clean Prospects into CRM only.
- prepare a bounded Email first-touch awaiting-approval draft.

WhatsApp first-touch remains disabled. It never approves, schedules, or sends.
"""
from __future__ import annotations
import os

import datetime as dt
import json
import re
from typing import Any

from db import get_conn, now_str
import agent_work_service as AWS
import prospect_inventory_v3 as INV
import daily_acquisition_service as DAS
import prospect_discovery_run_service as DISCOVERY_RUN
import prospect_discovery_worker as DISCOVERY_WORKER
import prospect_promotion_service as PROMOTION
import outcome_stability_service as OUTCOME_STABILITY
import research_budget_learning_service as RESEARCH_BUDGET_LEARNING
import prospect_source_allocation as SOURCE_ALLOCATION
import prospect_conversion_source_feedback as CONVERSION_FEEDBACK
import prospect_application_enrichment as APPLICATION_ENRICHMENT
import prospect_trade_enrichment as TRADE_ENRICHMENT
import acquisition_supply_slo as SUPPLY_SLO
import acquisition_supply_controller as SUPPLY_CONTROLLER
import prospect_source_pilot as SOURCE_PILOT
import prospect_weekend_acquisition as WEEKEND
import qg04_source_yield as QG04
import qg05_outcome_feedback as QG05
import qg06_novelty_conversion as QG06
import qg11_buyer_supply as QG11
import qg02_commercial_value as QG02
import p3_work_budget as P3_BUDGET

VERSION = "daily-acquisition-controller-v4"
LEARNING_OVERLAY_VERSION = "daily-acquisition-learning-overlay-v1"
SPA04_SOURCE_CANDIDATE_CAP = 12
MARKET_EXPLORATION_ZERO_STREAK=6
MARKET_EXPLORATION_MIN_RESULTS=60
MARKET_EXPLORATION_EVERY_N_RUNS=4


def _stagnant_market_exploration(conn, countries, *, as_of=None):
    """Use one *existing* country slot after sustained low-yield acquisition.

    Most runs continue along the registered-source/quality priority path.
    At most one in four runs can explore an otherwise neglected ENABLED
    country within the SAME explicit manual priority band. Never enable a
    country, change product scope, broaden quotas, or touch customer data.
    Only completed CRM-controlled runs qualify, not manual engineering tests.
    """
    now=as_of or dt.datetime.now()
    since=(now-dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    total_completed=int(conn.execute(
        """SELECT COUNT(*) FROM discovery_runs
           WHERE created_by='daily_acquisition' AND status='completed'
             AND started_at>=? AND started_at<=?""",
        (since,now.strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchone()[0] or 0)
    rows=[dict(r) for r in conn.execute(
        """SELECT id,country_scope,new_candidates,found_companies,started_at
           FROM discovery_runs
           WHERE created_by='daily_acquisition' AND status='completed'
             AND started_at>=? AND started_at<=?
           ORDER BY started_at DESC,id DESC LIMIT 120""",
        (since,now.strftime("%Y-%m-%d %H:%M:%S")),
    )]
    meta={
        "applied":False,"reason":"not_stagnant","checked_completed_runs":len(rows),
        "total_completed_runs_7d":total_completed,
        "selected_country":None,"no_additional_search_runs":True,
        "manual_priority_preserved":True,
        "buyer_and_contact_gates_unchanged":True,
    }
    recent=rows[:MARKET_EXPLORATION_ZERO_STREAK]
    if len(recent)<MARKET_EXPLORATION_ZERO_STREAK:
        meta["reason"]="insufficient_completed_runs";return None,meta
    if (any(int(r.get("new_candidates") or 0)>0 for r in recent)
            or sum(int(r.get("found_companies") or 0) for r in recent)
               <MARKET_EXPLORATION_MIN_RESULTS):
        return None,meta
    # Use the full count, not the capped 120-row history. Otherwise 120 % 4
    # would always be zero and exploration would fire on EVERY cycle.
    if total_completed%MARKET_EXPLORATION_EVERY_N_RUNS!=0:
        meta["reason"]="normal_source_priority_slot"
        return None,meta
    if not countries:
        meta["reason"]="no_enabled_countries";return None,meta
    manual_priority=_priority_rank(countries[0].get("priority"))
    eligible=[
        c for c in countries
        if _priority_rank(c.get("priority"))==manual_priority
    ]
    previously_seen={
        str(country).strip()
        for row in rows
        for country in _json_list(row.get("country_scope"))
    }
    unexplored=[
        c for c in eligible
        if str(c.get("country") or "") not in previously_seen
    ]
    if not unexplored:
        meta["reason"]="all_priority_band_markets_already_sampled"
        return None,meta
    # Prefer a country for which the CRM already knows a native-language
    # downstream buyer query, otherwise deterministic alphabetical rotation.
    # This is a search *scope* hint, NOT identity/product evidence.
    unexplored.sort(
        key=lambda c:(
            0 if str(c.get("country") or "") in QG11.LOCAL_APPLICATION_QUERIES else 1,
            str(c.get("country") or ""),
        )
    )
    picked=str(unexplored[0]["country"])
    meta.update({
        "applied":True,"reason":"sustained_zero_yield_market_coverage_gap",
        "selected_country":picked,"eligible_unexplored_markets":len(unexplored),
        "zero_yield_completed_runs":len(recent),
        "search_results_in_zero_streak":sum(int(r.get("found_companies") or 0) for r in recent),
        "max_run_share":"1_in_4",
    })
    return picked,meta


def _proven_inquiry_product_order(conn, active_codes: set[str]) -> list[str]:
    """Give live customer RFQ product mentions a cold-start bias, not approval.

    This selects a search scope only; the normal evidence, ICP and promotion
    guards remain unchanged. Unverified strings do not become product evidence.
    """
    hits: dict[str, int] = {}
    try:
        inbound = conn.execute(
            "SELECT subject,body_text FROM email_inbound "
            "WHERE kind='reply' AND match_status='applied' "
            "ORDER BY received_at_bj DESC LIMIT 30"
        ).fetchall()
    except Exception:
        return []
    for row in inbound:
        raw = (str(row["subject"] or "") + " " + str(row["body_text"] or "")).upper()
        for code in active_codes:
            if re.search(r"(?<![A-Z0-9])" + re.escape(code.upper()) + r"(?![A-Z0-9])", raw):
                hits[code] = hits.get(code, 0) + 1
    return sorted(hits, key=lambda code: (-hits[code], code))


def _json_list(raw: Any) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(x) for x in value] if isinstance(value, list) else []


def _priority_rank(value: str | None) -> int:
    return {"high": 0, "normal": 1, "low": 2}.get(
        str(value or "normal").strip().lower(), 1
    )


def _stable_scope_learning(conn) -> dict[str, Any]:
    """Read stable P2-01 evidence without mutating discovery policy."""
    try:
        stability = OUTCOME_STABILITY.calculate(conn)
    except Exception as exc:
        return {
            "version": LEARNING_OVERLAY_VERSION,
            "stability_version": getattr(OUTCOME_STABILITY, "VERSION", None),
            "status": "unavailable",
            "reason": f"stability_read_failed:{type(exc).__name__}",
            "country_directions": {},
            "product_directions": {},
            "source_directions": {},
            "stable_candidate_count": 0,
            "stability_auto_apply": False,
            "mutates_settings": False,
            "max_position_shift": 1,
        }

    country_directions: dict[str, str] = {}
    product_directions: dict[str, str] = {}
    source_directions: dict[str, str] = {}
    candidates = stability.get("stable_apply_candidates") or []
    for item in candidates:
        target = str(item.get("target") or "")
        direction = str(item.get("direction") or "")
        if direction not in {"increase", "decrease"}:
            continue
        value = str(item.get("value") or "").strip()
        if not value:
            continue
        dimension = str(item.get("dimension") or "")
        if target == "source_allocation" and dimension == "source":
            # DS-07 owns Source runtime allocation. Outcome Stability alone is
            # not enough to move source traffic.
            pass
        elif target == "discovery_scope_priority" and dimension == "country":
            country_directions[value] = direction
        elif target == "discovery_scope_priority" and dimension == "product":
            product_directions[value] = direction

    try:
        allocation = SOURCE_ALLOCATION.calculate(conn, stability=stability)
        source_directions = dict(allocation.get("runtime_directions") or {})
    except Exception as exc:
        allocation = {
            "version": getattr(SOURCE_ALLOCATION, "VERSION", None),
            "status": "unavailable",
            "runtime_directions": {},
            "error": f"{type(exc).__name__}:{exc}",
        }
        source_directions = {}

    return {
        "version": LEARNING_OVERLAY_VERSION,
        "stability_version": stability.get("version"),
        "status": stability.get("status") or "insufficient_or_unstable",
        "country_directions": country_directions,
        "product_directions": product_directions,
        "source_directions": source_directions,
        "source_allocation": allocation,
        "stable_candidate_count": len(candidates),
        "stability_auto_apply": bool(stability.get("auto_apply")),
        "mutates_settings": False,
        "max_position_shift": 1,
    }


def _research_budget_learning(conn) -> dict[str, Any]:
    try:
        result = RESEARCH_BUDGET_LEARNING.calculate(conn)
    except Exception as exc:
        return {
            "version": getattr(RESEARCH_BUDGET_LEARNING, "VERSION", None),
            "status": "unavailable",
            "reason": f"research_budget_learning_failed:{type(exc).__name__}",
            "stable_direction": None,
            "runtime_delta": 0,
            "max_runtime_delta": 1,
            "settings_auto_apply": False,
            "mutates_settings": False,
        }
    return {
        "version": result.get("version"),
        "status": result.get("status"),
        "stable_direction": result.get("stable_direction"),
        "runtime_delta": int(result.get("runtime_delta") or 0),
        "max_runtime_delta": int(result.get("max_runtime_delta") or 1),
        "settings_auto_apply": bool(result.get("settings_auto_apply")),
        "mutates_settings": bool(result.get("mutates_settings")),
        "windows": result.get("windows") or [],
    }


def _bounded_learning_reorder(rows, *, key_fn, direction_fn, can_swap=None):
    """Apply disjoint adjacent swaps so no item moves more than one position."""
    ordered = list(rows)
    moved = set()
    allowed = can_swap or (lambda _left, _right: True)

    for index in range(1, len(ordered)):
        current = ordered[index]
        previous = ordered[index - 1]
        current_key = key_fn(current)
        previous_key = key_fn(previous)
        if (
            current_key not in moved
            and previous_key not in moved
            and direction_fn(current) == "increase"
            and allowed(previous, current)
        ):
            ordered[index - 1], ordered[index] = current, previous
            moved.update({current_key, previous_key})

    for index in range(len(ordered) - 2, -1, -1):
        current = ordered[index]
        following = ordered[index + 1]
        current_key = key_fn(current)
        following_key = key_fn(following)
        if (
            current_key not in moved
            and following_key not in moved
            and direction_fn(current) == "decrease"
            and allowed(current, following)
        ):
            ordered[index], ordered[index + 1] = following, current
            moved.update({current_key, following_key})
    return ordered


def _scope_learning_direction(scope: dict[str, Any], product_directions: dict[str, str]) -> str | None:
    codes = [str(x) for x in scope.get("product_codes") or [] if str(x)]
    if not codes:
        return None
    directions = [product_directions.get(code) for code in codes]
    if directions and all(value == "increase" for value in directions):
        return "increase"
    if directions and all(value == "decrease" for value in directions):
        return "decrease"
    return None


def _active_discovery_run(conn) -> dict | None:
    row = conn.execute(
        """SELECT id,product_scope,country_scope,status,started_at
           FROM discovery_runs
           WHERE status IN ('pending','running')
           ORDER BY started_at,id LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None


def select_discovery_scope(conn) -> dict | None:
    """Pick an enabled country and active product scope deterministically."""
    active_run = _active_discovery_run(conn)
    if active_run:
        return {"blocked": "discovery_run_in_progress", "active_run": active_run}

    countries = [
        dict(r) for r in conn.execute(
            """SELECT country,priority FROM discovery_countries
               WHERE is_enabled=1"""
        )
    ]
    active_codes = {
        str(r["product_code"]) for r in conn.execute(
            "SELECT product_code FROM discovery_products WHERE is_active=1"
        )
    }
    if not countries or not active_codes:
        return None

    completed = [
        dict(r) for r in conn.execute(
            """SELECT product_scope,country_scope,started_at,created_by,
                      COALESCE(new_candidates,0) new_candidates,
                      COALESCE(qualified_candidates,0) qualified_candidates
               FROM discovery_runs
               WHERE status='completed'
               ORDER BY started_at,id"""
        )
    ]

    country_last: dict[str, str] = {}
    pair_last: dict[tuple[str, tuple[str, ...]], str] = {}
    scope_stats: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in completed:
        country_scope = _json_list(row.get("country_scope"))
        product_scope = tuple(_json_list(row.get("product_scope")))
        country = country_scope[0] if country_scope else ""
        started = str(row.get("started_at") or "")
        if country:
            country_last[country] = max(country_last.get(country, ""), started)
        if not product_scope or any(code not in active_codes for code in product_scope):
            continue
        pair_last[(country, product_scope)] = max(
            pair_last.get((country, product_scope), ""), started
        )
        stats = scope_stats.setdefault(
            product_scope,
            {"new": 0, "qualified": 0, "last_run": "", "runs": 0},
        )
        stats["new"] += int(row.get("new_candidates") or 0)
        stats["qualified"] += int(row.get("qualified_candidates") or 0)
        stats["last_run"] = max(str(stats["last_run"] or ""), started)
        stats["runs"] += 1

    # A new Lanjing database does not yet have historical productive scopes.
    # Existing cold-start logic always picked the alphabetically first product
    # (e.g. 3988), then permanently reused it after a zero-yield run. Instead
    # prioritize a product seen in real inbound inquiries, and rotate to an
    # untried active product while ALL previous scopes yielded zero candidates.
    inquiry_codes = _proven_inquiry_product_order(conn, active_codes)
    cold_start_unqualified = not any(
        int(stats["qualified"] or 0) > 0 for stats in scope_stats.values()
    )
    if cold_start_unqualified:
        tried_codes = {code for codes in scope_stats for code in codes}
        untried = [code for code in inquiry_codes + sorted(active_codes)
                   if code not in tried_codes]
        if untried:
            code = untried[0]
            scope_stats[(code,)] = {"new": 0, "qualified": 0,
                                    "last_run": "", "runs": 0}

    learning = _stable_scope_learning(conn)
    research_budget_learning = _research_budget_learning(conn)
    # Use actual buyer/channel/promotion outcomes, not raw search hits,
    # as bounded one-slot source rotation feedback. Stable owner-controlled
    # country priority and proven existing learning always take precedence.
    conversion_feedback = CONVERSION_FEEDBACK.report(conn)
    country_directions = {
        key: value for key, value in (learning.get("country_directions") or {}).items()
        if any(str(row.get("country") or "") == key for row in countries)
    }
    for country_name, direction in conversion_feedback.get("directions",{}).items():
        if (country_name not in country_directions
                and any(str(row.get("country") or "")==country_name for row in countries)):
            country_directions[country_name]=direction
    product_directions = {
        key: value for key, value in (learning.get("product_directions") or {}).items()
        if key in active_codes
    }

    # Keep manual high/normal/low country priority authoritative. Within one
    # priority band, a still-unproductive cold start should try audited public
    # industry directories before generic web-only alphabetical markets.
    source_counts: dict[str, int] = {}
    if not any(int(stats["qualified"] or 0) > 0 for stats in scope_stats.values()):
        for item in conn.execute(
            "SELECT country,COUNT(*) AS n FROM discovery_source_registry "
            "WHERE is_public=1 AND is_enabled=1 AND crawl_health='healthy' "
            "AND country IS NOT NULL GROUP BY country"
        ):
            source_counts[str(item["country"])] = int(item["n"])
    countries.sort(
        key=lambda x: (
            _priority_rank(x.get("priority")),
            0 if source_counts.get(str(x.get("country") or ""), 0) else 1,
            country_last.get(str(x.get("country") or ""), ""),
            -source_counts.get(str(x.get("country") or ""), 0),
            str(x.get("country") or ""),
        )
    )
    baseline_country = str(countries[0]["country"])
    countries = _bounded_learning_reorder(
        countries,
        key_fn=lambda x: str(x.get("country") or ""),
        direction_fn=lambda x: country_directions.get(str(x.get("country") or "")),
        can_swap=lambda left, right: _priority_rank(left.get("priority")) == _priority_rank(right.get("priority")),
    )
    # V3-11 is an independent commercial-outcome overlay, not the legacy
    # operational contact/draft yield feedback. Disabled unless both owner
    # rollout flags are set; no stacking on an already changed country order.
    import acquisition_commercial_feedback_v3 as V311
    v311={"version":V311.VERSION,"runtime_enabled":V311.enabled(),"applied":False,
          "status":"advisory_only","directions":{}}
    if V311.enabled():
        try:
            feedback=V311.report(conn)
            countries,applied=V311.bounded_country(countries,feedback,priority_rank=_priority_rank,
                protected=str(countries[0]["country"])!=baseline_country or bool(country_directions))
            v311.update(status=feedback["status"],applied=applied,
                directions={r["value"]:r["direction"] for r in feedback["recommendations"] if r["dimension"]=="country"},
                as_of=feedback["as_of"],max_position_shift=1)
        except Exception as exc:
            v311.update(status="unavailable",error=type(exc).__name__)
    # Registered sources are strong cold-start defaults, but must not create
    # a permanent five-country loop while other enabled markets receive no
    # acquisition work. One bounded exploratory slot, conditional on observed
    # 6-run zero yield, uses the SAME scheduled Discovery run budget.
    exploratory_country, market_exploration = _stagnant_market_exploration(
        conn,countries
    )
    if exploratory_country:
        v311["applied"]=False
        v311["protected_exploration"]=True
        countries.sort(
            key=lambda x:0 if str(x.get("country") or "")==exploratory_country else 1
        )
    country = str(countries[0]["country"])

    scopes: list[dict[str, Any]] = []
    for codes, stats in scope_stats.items():
        quality_rate = (
            float(stats["qualified"]) / float(stats["new"])
            if int(stats["new"] or 0) > 0 else 0.0
        )
        scopes.append({
            "product_codes": list(codes),
            "new": int(stats["new"]),
            "qualified": int(stats["qualified"]),
            "runs": int(stats["runs"]),
            "quality_rate": quality_rate,
            "last_run": str(stats["last_run"] or ""),
            "pair_last": pair_last.get((country, codes), ""),
        })
    if not scopes:
        scopes = [{
            "product_codes": [(inquiry_codes or sorted(active_codes))[0]],
            "new": 0,
            "qualified": 0,
            "quality_rate": 0.0,
            "last_run": "",
            "pair_last": "",
        }]

    # Prefer historically productive scopes, while rotating the least recently
    # used scope for this country first. Settings remain authoritative.
    scopes.sort(
        key=lambda x: (
            0 if cold_start_unqualified and not x.get("runs") else 1,
            x["pair_last"],
            0 if x["qualified"] > 0 else 1,
            -x["quality_rate"],
            -x["qualified"],
            tuple(x["product_codes"]),
        )
    )
    baseline_product_codes = list(scopes[0]["product_codes"])
    scopes = _bounded_learning_reorder(
        scopes,
        key_fn=lambda x: tuple(x.get("product_codes") or []),
        direction_fn=lambda x: _scope_learning_direction(x, product_directions),
    )
    chosen = scopes[0]
    selected_product_codes = list(chosen["product_codes"])
    selected_product_codes, commercial_priority = QG02.choose_search_scope(
        conn, selected_product_codes, active_codes, country, completed,
    )
    if commercial_priority.get("applied"):
        chosen = next((
            candidate for candidate in scopes
            if list(candidate["product_codes"]) == selected_product_codes
        ), {"product_codes": selected_product_codes, "new": 0,
            "qualified": 0, "quality_rate": 0.0, "last_run": ""})
    learning_overlay = {
        **learning,
        "country_directions": country_directions,
        "product_directions": product_directions,
        "baseline_country": baseline_country,
        "selected_country": country,
        "baseline_product_codes": baseline_product_codes,
        "selected_product_codes": selected_product_codes,
        "manual_country_priority_authoritative": True,
        "research_budget": research_budget_learning,
        "commercial_priority": commercial_priority,
        "market_exploration": market_exploration,
        "v311_commercial_feedback":v311,
        "country_conversion_feedback": {
            "version": conversion_feedback.get("version"),
            "status": conversion_feedback.get("status"),
            "directions": conversion_feedback.get("directions",{}),
            "no_auto_promotion": True,
            "no_source_setting_mutation": True,
        },
        "query_conversion_feedback": {
            "version": conversion_feedback.get("version"),
            "status": conversion_feedback.get("status"),
            "directions": conversion_feedback.get("query_directions",{}),
            "max_adjacent_swap_per_run": 1,
            "source_probes_protected": True,
            "no_query_budget_increase": True,
        },
        "applied": bool(
            country != baseline_country
            or selected_product_codes != baseline_product_codes
            or int(research_budget_learning.get("runtime_delta") or 0) != 0
        ),
        "scope_applied": bool(
            country != baseline_country or selected_product_codes != baseline_product_codes
        ),
    }
    return {
        "country": country,
        "country_priority": countries[0].get("priority") or "normal",
        "product_codes": selected_product_codes,
        "historical_new_candidates": chosen["new"],
        "historical_qualified": chosen["qualified"],
        "historical_quality_rate": chosen["quality_rate"],
        "learning_overlay": learning_overlay,
    }


def _country_promotion_priority_map(conn) -> dict[str, int]:
    """Reuse existing discovery_countries configuration to rank promotion
    candidates by market priority (no hardcoded country lists).
    """
    from importers import common as C
    priority_order = {"high": 0, "normal": 1, "low": 2}
    ranks: dict[str, int] = {}
    try:
        rows = conn.execute("SELECT country, is_enabled, priority FROM discovery_countries").fetchall()
    except Exception:
        return ranks
    for r in rows:
        country = str(r["country"] or "").strip()
        if not country:
            continue
        enabled = bool(r["is_enabled"])
        prio = str(r["priority"] or "normal").strip().lower()
        rank = priority_order.get(prio, 2) if enabled else 3
        ranks[country.casefold()] = rank
        norm = C.normalize_country(country)
        if norm:
            ranks[str(norm).strip().casefold()] = rank
    return ranks


def _candidate_channel_map(conn, candidate_ids: list[str]) -> dict[str, str]:
    """Classify candidates into acquisition channel buckets for fair promotion interleaving."""
    if not candidate_ids:
        return {}
    out: dict[str, str] = {}
    ph = ",".join("?" for _ in candidate_ids)
    try:
        rows = conn.execute(
            f"""SELECT candidate_id, evidence_type
                FROM prospect_evidence
                WHERE candidate_id IN ({ph})
                  AND evidence_type IN (
                      'exhibition_directory', 'exhibition',
                      'google_maps_places',
                      'association_directory', 'association'
                  )""",
            tuple(candidate_ids),
        ).fetchall()
    except Exception:
        return out
    rank = {"exhibition": 0, "google_maps": 1, "association": 2}
    for r in rows:
        cid = str(r["candidate_id"])
        et = str(r["evidence_type"] or "").lower()
        if "exhibition" in et:
            ch = "exhibition"
        elif et == "google_maps_places":
            ch = "google_maps"
        elif "association" in et:
            ch = "association"
        else:
            continue
        prev = out.get(cid)
        if prev is None or rank[ch] < rank[prev]:
            out[cid] = ch
    return out


def _interleave_by_channel_within_country_tier(
    conn, rows: list[dict], country_ranks: dict[str, int], normalize_fn
) -> list[dict]:
    """Preserve country-tier priority (high -> normal -> low) while round-robin interleaving
    channels (exhibition -> google_maps -> association -> web_other) inside each tier so no
    single high-score channel starves exhibitions or associations out of daily promotion slots."""
    if len(rows) <= 1:
        return rows
    ch_map = _candidate_channel_map(conn, [str(r["id"]) for r in rows])
    channel_order = ("exhibition", "google_maps", "association", "web_other")

    def _c_rank(r: dict) -> int:
        if not country_ranks:
            return 0
        raw_c = str(r.get("country") or r.get("target_country") or "").strip()
        norm_c = str(normalize_fn(raw_c) or "").strip()
        return country_ranks.get(raw_c.casefold(), country_ranks.get(norm_c.casefold(), 2))

    def _inner_key(r: dict):
        return (
            -int(r.get("review_priority") or 0),
            -int(r.get("total_score") or 0),
            str(r.get("updated_at") or ""),
            str(r.get("id") or ""),
        )

    by_tier: dict[int, dict[str, list[dict]]] = {}
    for r in rows:
        tier = _c_rank(r)
        ch = ch_map.get(str(r["id"]), "web_other")
        by_tier.setdefault(tier, {c: [] for c in channel_order})[ch].append(r)

    ordered: list[dict] = []
    for tier in sorted(by_tier.keys()):
        buckets = by_tier[tier]
        for c in channel_order:
            buckets[c].sort(key=_inner_key)
        idx = {c: 0 for c in channel_order}
        while True:
            progressed = False
            for c in channel_order:
                if idx[c] < len(buckets[c]):
                    ordered.append(buckets[c][idx[c]])
                    idx[c] += 1
                    progressed = True
            if not progressed:
                break
    return ordered


def _promotable_ids(conn, limit: int, *, diagnostics=None) -> list[str]:
    from importers import common as C
    rows = [
        dict(r) for r in conn.execute(
            """SELECT pc.id,pc.discovery_status,pc.country,pc.target_country,
                      pc.review_priority,pc.total_score,pc.updated_at
               FROM prospect_candidates pc
               WHERE pc.crm_customer_id IS NULL
                 AND pc.discovery_status IN ('qualified','discovered')
                 AND pc.country_validation_status='confirmed'
                 AND pc.buyer_fit IN ('target_buyer','distributor_buyer')
                 AND EXISTS(SELECT 1 FROM prospect_contacts c WHERE c.candidate_id=pc.id AND c.verification_status='accepted')
                 AND (pc.discovery_status='qualified' OR ?=1 OR EXISTS(
                     SELECT 1 FROM prospect_product_matches m WHERE m.candidate_id=pc.id AND m.match_type IN ('strong','medium')))
                 AND NOT EXISTS(
                   SELECT 1 FROM discovery_runs dr
                   WHERE dr.id=pc.discovery_run_id AND dr.created_by IN ('ds04_pilot','lookalike_pilot')
                 )
               ORDER BY pc.review_priority DESC,pc.total_score DESC,pc.updated_at,pc.id
               """,(int(os.environ.get("CRM_PROSPECT_CATEGORY_RESEARCH_V2")=="1"),)
        )
    ]
    country_ranks = _country_promotion_priority_map(conn)
    rows = _interleave_by_channel_within_country_tier(conn, rows, country_ranks, C.normalize_country)
    _,duplicates=INV.canonical(conn)
    out: list[str] = []
    if diagnostics is not None:diagnostics.update(guard_ready=0,guard_errors=0,excluded_by_status=0)
    if limit<=0:return out
    for row in rows:
        if row["id"] in duplicates:continue
        try:
            guard = PROMOTION.promotion_guard(conn, row["id"])
        except Exception:
            if diagnostics is not None:diagnostics["guard_errors"]+=1
            continue
        if not guard.get("automatic_can_promote",guard.get("can_promote")):
            continue
        if guard.get("requires_mixed_confirmation"):continue
        if diagnostics is not None:diagnostics["guard_ready"]+=1
        if row["discovery_status"]=="discovered" and not (guard.get("category_research_eligible") or (guard.get("product_evidence_v3") or {}).get("explicit_grade_verified")):
            if diagnostics is not None:diagnostics["excluded_by_status"]+=1
            continue
        out.append(str(row["id"]))
        if len(out) >= limit and diagnostics is None:
            break
    return out[:limit]


def _owner_has_cold_slot(conn,cid):
    import approval_budget_service as B
    if not B.CONFIG.enabled(conn):return True
    budget=B.check(conn,"email",customer_id=cid)
    if not budget["allowed"]:return False
    return budget["remaining"]["email"]>0 and budget["remaining"]["total"]>0


def _first_touch_task_ids(conn, limit: int) -> list[str]:
    out=[]
    for tid in INV.first_touch_candidates(conn)["tasks"]:
        row=conn.execute("SELECT customer_id FROM tasks WHERE id=?",(tid,)).fetchone()
        if row and _owner_has_cold_slot(conn,row[0]):out.append(tid)
    return out[:max(0,int(limit))]


def _daily_promoted_candidate_ids(conn, limit: int) -> list[str]:
    out=[]
    for pid in INV.first_touch_candidates(conn)["candidates"]:
        row=conn.execute("SELECT crm_customer_id FROM prospect_candidates WHERE id=?",(pid,)).fetchone()
        if row and _owner_has_cold_slot(conn,row[0]):out.append(pid)
    return out[:max(0,int(limit))]


def _draft_approval_limits(snap: dict[str, Any]) -> dict[str, int]:
    """Email first-touch uses canonical live owner capacity at every write."""
    return {}


def _safety(execution_enabled: bool) -> dict[str, bool]:
    return {
        "creates_outbound_drafts": bool(execution_enabled),
        "first_touch_email_only": True,
        "whatsapp_first_touch_enabled": False,
        "auto_approve": False,
        "auto_schedule": False,
        "auto_send": False,
        "supply_recovery_enabled": bool(execution_enabled),
        "supply_recovery_research_discovery_only": True,
        "supply_recovery_changes_quality_gates": False,
        "supply_recovery_auto_send": False,
    }


def _refresh_daily_run(runtime: dict[str, Any] | None) -> dict:
    conn = get_conn()
    try:
        out = DAS.ensure_today_run(
            conn, runtime=runtime, actor="daily_acquisition"
        )
        conn.commit()
        return out
    finally:
        conn.close()


def _finish(
    *,
    runtime: dict[str, Any] | None,
    action: str,
    stop_reason: str | None = None,
    error: str | None = None,
) -> tuple[dict, dict | None]:
    refreshed = _refresh_daily_run(runtime)
    run = refreshed.get("run") or {}
    run_id = run.get("id")
    if run_id:
        conn = get_conn()
        try:
            conn.execute(
                """UPDATE acquisition_daily_runs
                   SET last_action=?,stop_reason=?,last_error=?,updated_at=?
                   WHERE id=?""",
                (action, stop_reason, error, now_str(), run_id),
            )
            conn.commit()
            day = run["business_date"]
            timezone = run["timezone"]
            final_run = DAS.get_run(conn, day=day, timezone=timezone)
            final_preview = DAS.preview(conn, runtime=runtime)
        finally:
            conn.close()
        return final_preview, final_run
    return refreshed["preview"], refreshed.get("run")


def _finish_no_work(
    initial: dict[str, Any], *, action: str, stop_reason: str,
) -> tuple[dict, dict | None]:
    """Update a cooldown marker without recalculating the unchanged funnel.

    Unlike research, promotion, and drafts, no discovery worker or customer
    state changed. The already-computed preview is authoritative for this
    cycle. Avoid an expensive duplicate ensure+preview inside _finish().
    """
    run = dict(initial.get("run") or {})
    if run.get("id"):
        conn = get_conn()
        try:
            conn.execute(
                """UPDATE acquisition_daily_runs
                   SET last_action=?,stop_reason=?,last_error=NULL,updated_at=?
                   WHERE id=?""",
                (action, stop_reason, now_str(), run["id"]),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        run.update({
            "last_action": action,
            "stop_reason": stop_reason,
            "last_error": None,
        })
    return initial["preview"], run


def _supply_recovery_overlay(
    snap: dict[str, Any], runtime: dict[str, Any] | None
) -> tuple[dict, dict]:
    """Build SLO-04 recovery guidance from the same Daily snapshot."""
    conn = get_conn()
    try:
        supply_snapshot = SUPPLY_SLO.snapshot(
            conn,
            runtime=runtime,
            daily_snapshot=snap,
        )
        plan = SUPPLY_CONTROLLER.plan(
            conn,
            runtime=runtime,
            supply_snapshot=supply_snapshot,
        )
        return supply_snapshot, plan
    finally:
        conn.close()


def _effective_supply_lane(
    snap: dict[str, Any], plan: dict[str, Any]
) -> dict[str, Any]:
    """Overlay Supply recovery without bypassing existing hard caps."""
    decision = snap.get("decision") or {}
    base_lane = decision.get("next_lane")
    recommended = str(plan.get("recommended_lane") or "none")
    decision_stop_reason = str(decision.get("stop_reason") or "")
    out = {
        "version": "slo04-supply-overlay-v1",
        "planner_mode": plan.get("mode"),
        "planner_recommendation": recommended,
        "base_lane": base_lane,
        "selected_lane": base_lane,
        "next_action": base_lane or (
            "wait_until_next_capacity_window"
            if decision_stop_reason == "research_quality_cap_reached" else "none"
        ),
        "actionable": base_lane in {"research", "discovery", "promotion", "first_touch_draft"},
        "recommendation_executable": bool(base_lane and base_lane == recommended),
        "blocked_recommendation": None,
        "applied": False,
        "reason": "base_daily_acquisition_decision",
        "recovery_stage": plan.get("recovery_stage"),
        "recommended_action": plan.get("recommended_action"),
    }
    # Preserve already-actionable promotion/first-touch work, but otherwise make
    # the hard-cap wait explicit even when the advisory planner recommends no
    # lane at all. A null recommendation must not hide a blocked recovery state.
    if base_lane in {"first_touch_draft", "promotion"}:
        out["reason"] = "protected_closest_to_value_lane"
        return out
    if decision_stop_reason == "research_quality_cap_reached" and not (
        (snap.get("policy") or {}).get("research_budget_scope") and recommended=="discovery"
    ):
        blocked = recommended if recommended in {"research", "discovery"} else None
        reason = (
            f"research_quality_cap_blocks_{recommended}"
            if blocked else "research_quality_cap_waiting"
        )
        out.update({
            "reason": reason,
            "stop_reason": decision_stop_reason,
            "selected_lane": None,
            "next_action": "wait_until_next_capacity_window",
            "actionable": False,
            "recommendation_executable": False,
            "blocked_recommendation": blocked,
        })
        return out

    if plan.get("mode") != "advisory_only" or recommended not in {"research", "discovery"}:
        return out
    policy = snap.get("policy") or {}
    if not policy.get("enabled", True):
        out["reason"] = "daily_acquisition_policy_disabled"
        return out
    if not (snap.get("system_health") or {}).get("healthy", True):
        out["reason"] = "system_unhealthy"
        return out
    metrics = snap.get("metrics") or {}
    inventory = snap.get("inventory") or {}

    if recommended == "research":
        remaining = max(
            0,
            int(policy.get("daily_research_hard_cap") or 0)
            - int(metrics.get("research_budget_consumed", metrics.get("researched", 0)) or 0),
        )
        remaining = int((snap.get("research_budget_continuity") or {}).get("remaining_slots", remaining))
        research_backlog = int(inventory.get("research_backlog") or 0)
        if remaining <= 0 or research_backlog <= 0:
            out["reason"] = "research_cap_or_backlog_blocked"
            out["recommendation_executable"] = False
            out["blocked_recommendation"] = "research"
            if base_lane is None:
                out["actionable"] = False
                out["next_action"] = (
                    "wait_until_next_capacity_window" if remaining <= 0
                    else "wait_for_research_inventory"
                )
            return out
        # Research is closer to value than Discovery, so it may replace a
        # base Discovery decision or revive a paused/completed Daily decision.
        out.update({
            "selected_lane": "research",
            "next_action": "research",
            "actionable": True,
            "recommendation_executable": True,
            "blocked_recommendation": None,
            "applied": base_lane != "research",
            "reason": "supply_recovery_existing_inventory",
        })
        return out

    backlog_room = max(
        0,
        int(policy.get("max_discovery_backlog") or 0)
        - int(inventory.get("discovery_executable_backlog",
                            inventory.get("discovery_backlog")) or 0),
    )
    if backlog_room <= 0:
        out["reason"] = "discovery_backlog_hard_cap"
        out["recommendation_executable"] = False
        out["blocked_recommendation"] = "discovery"
        if base_lane is None:
            out["next_action"] = "wait_for_discovery_buffer_capacity"
            out["actionable"] = False
        return out
    if base_lane == "research":
        out["reason"] = "research_lane_kept_closer_to_value"
        return out
    out.update({
        "selected_lane": "discovery",
        "next_action": "discovery",
        "actionable": True,
        "recommendation_executable": True,
        "blocked_recommendation": None,
        "applied": base_lane != "discovery",
        "reason": "supply_buffer_refill",
    })
    return out


def _supply_research_demand(plan: dict[str, Any]) -> int:
    deficits = (plan.get("effective_deficits") or {}).get("quality") or {}
    return max(
        1,
        int(deficits.get("development_ready") or 0),
        int(deficits.get("buyer_icp") or 0),
        int(deficits.get("application_ready") or 0),
    )


def _apply_supply_discovery_scope(
    conn, scope: dict[str, Any], plan: dict[str, Any]
) -> dict[str, Any]:
    """Merge Planner Source choice with the already-selected Discovery scope.

    Manual country settings stay authoritative. If the Planner's preferred
    Source belongs to another country, try another eligible Planner Source for
    the selected country; otherwise fall back to Web Search.
    """
    scope = dict(scope)
    overlay = dict(scope.get("learning_overlay") or {})
    planner_source_id = str(plan.get("source_id") or "")
    provider = str(plan.get("provider") or "")
    selected_country = str(scope.get("country") or "").strip()
    recovery = {
        "version": "slo04-supply-overlay-v1",
        "stage": plan.get("recovery_stage"),
        "action": plan.get("recommended_action"),
        "provider": provider or None,
        "planner_source_id": planner_source_id or None,
        "source_id": planner_source_id or None,
        "selected_country": selected_country or None,
        "web_search_only": provider == "web_search",
        "mutates_settings": False,
        "changes_quality_gates": False,
        "manual_country_priority_authoritative": True,
    }

    source_id = planner_source_id
    if provider == "pilot_source":
        eligible = [
            row for row in ((plan.get("source_recovery") or {}).get("sources") or [])
            if row.get("eligible_now")
            and row.get("portfolio_advisory_eligible", row.get("eligible_now"))
            and str(row.get("country") or "").strip().lower() == selected_country.lower()
        ]
        # Fair same-country rotation across Exhibition / Association / Public Directory:
        # pick the least-recently-attempted eligible source (never-run first), and
        # break ties strictly by exhibition scale & industry clout (`source_scale_rank`)
        # so Tier 1 global flagships (K Show -> Fakuma / PLAST Milan -> Regional) run first.
        if len(eligible) > 1:
            import prospect_lanjing_curated_directory_provider as PLCURATED

            eligible.sort(
                key=lambda r: (
                    str(r.get("last_attempt_at") or ""),
                    PLCURATED.source_scale_rank(r.get("source_id")),
                    str(r.get("source_id") or ""),
                )
            )
            source_id = str(eligible[0].get("source_id") or "")
        elif source_id and not any(str(row.get("source_id") or "") == source_id for row in eligible):
            source_id = str(eligible[0].get("source_id") or "") if eligible else ""
        elif not source_id and eligible:
            source_id = str(eligible[0].get("source_id") or "")

        if source_id:
            source = conn.execute(
                """SELECT id,country,source_type,is_enabled
                   FROM discovery_source_registry WHERE id=?""",
                (source_id,),
            ).fetchone()
            if (
                source
                and int(source["is_enabled"] or 0)
                and str(source["country"] or "").strip().lower() == selected_country.lower()
            ):
                recovery["source_id"] = source_id
                recovery["source_country_applied"] = True
                selected_recovery = next(
                    (
                        row for row in eligible
                        if str(row.get("source_id") or "") == source_id
                    ),
                    {},
                )
                recovery["portfolio_tier"] = selected_recovery.get("portfolio_tier")
                recovery["portfolio_advisory_eligible"] = bool(
                    selected_recovery.get("portfolio_advisory_eligible", True)
                )
                recovery["bounded_candidate_cap"] = SPA04_SOURCE_CANDIDATE_CAP
                recovery["source_result_cap"] = SOURCE_PILOT.PILOT_SOURCE_RESULT_CAP
                overlay["source_pilot"] = {
                    "enabled": True,
                    "source_first": True,
                    "max_queries_total": 1,
                    "source_ids": [source_id],
                    "source_result_cap": SOURCE_PILOT.PILOT_SOURCE_RESULT_CAP,
                    "runtime_mode": "spa04_bounded_runtime",
                    "portfolio_tier": selected_recovery.get("portfolio_tier"),
                    "auto_first_touch": False,
                }
            else:
                recovery["source_country_applied"] = False
                recovery["source_blocked"] = "source_not_compatible_with_selected_country"
                recovery["fallback_from_source_id"] = planner_source_id or source_id or None
                recovery["provider"] = "web_search"
                recovery["source_id"] = None
                recovery["web_search_only"] = True
        else:
            recovery["source_country_applied"] = False
            recovery["source_blocked"] = "no_eligible_source_for_selected_country"
            recovery["fallback_from_source_id"] = planner_source_id or None
            recovery["provider"] = "web_search"
            recovery["source_id"] = None
            recovery["web_search_only"] = True

    overlay["supply_recovery"] = recovery
    scope["learning_overlay"] = overlay
    scope["supply_recovery"] = recovery
    return scope


def run_once(
    *,
    limit: int = 5,
    runtime: dict[str, Any] | None = None,
    isolated_evidence_only: bool = False,
) -> dict[str, Any]:
    """Execute at most one bounded acquisition lane.

    When `isolated_evidence_only=True` (used during upstream 4192/4193 mail-hub
    outages), ONLY strictly read-only/non-sending evidence lanes (`research` or
    `discovery`) may execute. CRM promotion and first-touch draft creation are
    hard-blocked so prospect discovery/research never stalls while outbound
    remains fail-closed.
    """
    cap = max(1, min(int(limit or 5), 20))
    initial = _refresh_daily_run(runtime)
    snap = initial["preview"]
    acquisition_run_id = str((initial.get("run") or {}).get("id") or "").strip() or None

    if not DAS.CONTROLLER_ENABLED:
        return {
            "ok": True,
            "version": VERSION,
            "execution_enabled": False,
            "isolated_evidence_only": bool(isolated_evidence_only),
            "action": "disabled",
            "selected": 0,
            "safety": _safety(False),
            "preview": snap,
        }

    try:
        supply_snapshot, supply_plan = _supply_recovery_overlay(snap, runtime)
    except Exception as exc:
        supply_snapshot = None
        supply_plan = {
            "version": getattr(SUPPLY_CONTROLLER, "VERSION", None),
            "mode": "unavailable",
            "recommended_lane": "none",
            "recovery_stage": "HOLD",
            "recommended_action": "planner_unavailable",
            "reason": f"{type(exc).__name__}:{exc}",
        }
    supply_overlay = _effective_supply_lane(snap, supply_plan)

    decision = snap.get("decision") or {}
    lane = supply_overlay.get("selected_lane")
    deficits = snap.get("deficits") or {}
    inventory = snap.get("inventory") or {}

    if isolated_evidence_only:
        if lane not in {"research", "discovery"}:
            metrics_iso = snap.get("metrics") or {}
            policy_iso = snap.get("policy") or {}
            cont_iso = snap.get("research_budget_continuity") or {}
            res_rem_iso = int(
                cont_iso.get(
                    "released_remaining_slots",
                    cont_iso.get(
                        "remaining_slots",
                        max(
                            0,
                            int(policy_iso.get("daily_research_hard_cap") or 0)
                            - int(
                                metrics_iso.get(
                                    "research_budget_consumed",
                                    metrics_iso.get("researched", 0),
                                )
                                or 0
                            ),
                        ),
                    ),
                )
                or 0
            )
            backlog_room_iso = max(
                0,
                int(policy_iso.get("max_discovery_backlog") or 0)
                - int(
                    inventory.get(
                        "discovery_executable_backlog",
                        inventory.get("discovery_backlog"),
                    )
                    or 0
                ),
            )
            if int(inventory.get("research_backlog") or 0) > 0 and res_rem_iso > 0:
                lane = "research"
            elif backlog_room_iso > 0 and int(deficits.get("discovered") or 0) > 0:
                lane = "discovery"
            else:
                lane = "isolated_mail_outage_no_readonly_work"

    if (
        not isolated_evidence_only
        and (decision.get("mode") in {"paused", "completed"} or not lane)
        and not supply_overlay.get("applied")
    ):
        action = str(
            decision.get("stop_reason") or decision.get("mode") or "idle"
        )
        preview, run = _finish(
            runtime=runtime,
            action=action,
            stop_reason=decision.get("stop_reason"),
        )
        return {
            "ok": True,
            "version": VERSION,
            "execution_enabled": True,
            "isolated_evidence_only": False,
            "action": action,
            "selected": 0,
            "daily_run": run,
            "supply_recovery": {
                "snapshot_state": (supply_snapshot or {}).get("state"),
                "plan": supply_plan,
                "overlay": supply_overlay,
            },
            "safety": _safety(True),
            "preview": preview,
        }

    discovery_backoff = None
    if lane == "discovery":
        # Reads only autonomous completed runs; NEVER delay the higher-value
        # research, promotion or approved first-touch preparation lanes.
        conn = get_conn()
        try:
            discovery_backoff = P3_BUDGET.discovery_backoff(conn)
        finally:
            conn.close()
        if discovery_backoff["active"]:
            lane = "discovery_cooldown"

    if lane == "first_touch_draft":
        capacity = snap.get("acquisition_capacity") or {}
        usable = capacity.get("usable_slots") or {}
        requested = min(
            cap,
            int(inventory.get("first_touch_executable_backlog",inventory.get("first_touch_backlog")) or 0),
            int(usable.get("total") or 0),
            int(usable.get("email") or 0),
        )
        conn = get_conn()
        try:
            plan=DAS.first_touch_capacity_plan(conn,limit=requested)
            task_ids=plan["tasks"]
            candidate_ids=plan["candidates"]
        finally:
            conn.close()
        approval_limits = _draft_approval_limits(snap)
        items = []
        for task_id in task_ids:
            conn = get_conn()
            try:
                out = AWS.prepare_existing_first_touch_draft(
                    conn,
                    task_id,
                    allowed_channels={"email"},
                    approval_limits=approval_limits,
                    actor="daily_acquisition",
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            items.append({"kind": "task", "source_id": task_id, **out})
        for candidate_id in candidate_ids:
            out = AWS.prepare_daily_acquisition_first_touch(
                candidate_id, approval_limits=approval_limits
            )
            items.append({
                "kind": "candidate",
                "source_id": candidate_id,
                **out,
            })
        created = sum(1 for item in items if item.get("created"))
        blocked = sum(1 for item in items if item.get("blocked"))
        stop_reason = None
        if any(x.get("blocked") == "approval_capacity_reserved" for x in items):
            stop_reason = "approval_capacity_reserved"
        elif requested > 0 and created == 0:
            stop_reason = str(next((x.get("failure_kind") or x.get("blocked") for x in items if x.get("blocked")),"no_eligible_first_touch"))[:160]
        result = {
            "action": "first_touch_draft",
            "selected": len(items),
            "created": created,
            "blocked": blocked,
            "items": items,
            "approval_limits": approval_limits,
            "stop_reason": stop_reason,
            "creates_outbound_drafts": True,
            "channel": "email",
        }

    elif lane == "research":
        metrics = snap.get("metrics") or {}
        policy = snap.get("policy") or {}
        research_remaining = max(
            0,
            int(policy.get("daily_research_hard_cap") or 0)
            - int(metrics.get("research_budget_consumed", metrics.get("researched", 0)) or 0),
        )
        continuity = snap.get("research_budget_continuity") or {}
        research_remaining = int(
            continuity.get("released_remaining_slots", continuity.get("remaining_slots", research_remaining))
        )
        desired = int(deficits.get("researched") or 0)
        if int(deficits.get("qualified") or 0) > 0:
            desired = max(desired, research_remaining)
        if (
            lane == "research"
            and str(supply_plan.get("recommended_lane") or "") == "research"
        ):
            desired = max(desired, _supply_research_demand(supply_plan))
        requested = min(
            cap,
            desired,
            int(inventory.get("research_backlog") or 0),
            research_remaining,
        )
        triage_slots_val = int(continuity.get("triage_remaining_slots", 0))
        new_slots_val = (
            int(continuity["new_remaining_slots"])
            if "new_remaining_slots" in continuity
            else None
        )
        out = (
            AWS.process_research_only_batch(
                requested,
                actor="daily_acquisition",
                acquisition_run_id=acquisition_run_id,
                triage_slots=triage_slots_val,
                new_slots=new_slots_val,
            )
            if requested > 0
            else {"summary": {"selected": 0}, "results": []}
        )
        selected = int((out.get("summary") or {}).get("selected") or 0)
        application_enrichment = {"version": getattr(APPLICATION_ENRICHMENT, "VERSION", None), "selected": 0, "status": "not_run"}
        trade_enrichment = {"version": getattr(TRADE_ENRICHMENT, "VERSION", None), "selected": 0, "status": "not_run"}
        if requested > 0:
            touched=INV.touched_ids(out)
            try:
                application_enrichment = APPLICATION_ENRICHMENT.run_batch(limit=min(2, requested),exclude_candidate_ids=touched)
            except Exception as exc:
                application_enrichment = {
                    "version": getattr(APPLICATION_ENRICHMENT, "VERSION", None),
                    "selected": 0,
                    "status": "error",
                    "error": f"{type(exc).__name__}:{exc}",
                }
            try:
                trade_enrichment = TRADE_ENRICHMENT.run_batch(limit=min(2, requested),exclude_candidate_ids=touched | INV.touched_ids(application_enrichment))
            except Exception as exc:
                trade_enrichment = {
                    "version": getattr(TRADE_ENRICHMENT, "VERSION", None),
                    "selected": 0,
                    "status": "error",
                    "error": f"{type(exc).__name__}:{exc}",
                }
        stop_reason = None if selected > 0 else "quality_below_threshold"
        result = {
            "action": "research",
            "selected": selected,
            "result": out,
            "application_enrichment": application_enrichment,
            "trade_enrichment": trade_enrichment,
            "stop_reason": stop_reason,
            "creates_outbound_drafts": False,
        }

    elif lane == "promotion":
        promo_plan = snap.get("promotion_quota_plan") or {}
        per_tick_promo_cap = min(cap, 2) if promo_plan.get("enabled") else cap
        requested = min(
            per_tick_promo_cap,
            int(deficits.get("promoted") or 0),
            int(inventory.get("promotable_backlog") or 0),
        )
        conn = get_conn()
        try:
            ids = _promotable_ids(conn, requested)
        finally:
            conn.close()
        items = [
            AWS.promote_only(candidate_id, actor="daily_acquisition")
            for candidate_id in ids
        ]
        promoted = sum(1 for item in items if item.get("promoted"))
        stop_reason = None if ids else "promotion_guard_blocked"
        result = {
            "action": "promotion",
            "selected": len(ids),
            "promoted": promoted,
            "blocked": len(ids) - promoted,
            "items": items,
            "stop_reason": stop_reason,
            "creates_outbound_drafts": False,
        }

    elif lane == "discovery":
        deficit = int(deficits.get("discovered") or 0)
        supply_gap = 0
        if str(supply_plan.get("recommended_lane") or "") == "discovery":
            buffer = ((supply_snapshot or {}).get("buffer_status") or {}).get(
                "discovery_backlog"
            ) or {}
            current = int(buffer.get("current") or 0)
            target = int(buffer.get("target") or 0)
            floor = int(buffer.get("floor") or 0)
            supply_gap = max(1, target - current, floor - current)
        backlog_room = max(
            0,
            int(snap["policy"]["max_discovery_backlog"])
            - int(inventory.get("discovery_executable_backlog",
                                inventory.get("discovery_backlog")) or 0),
        )
        candidate_limit = min(cap, max(deficit, supply_gap), backlog_room)
        conn = get_conn()
        try:
            scope = select_discovery_scope(conn)
            if (
                scope
                and not scope.get("blocked")
                and str(supply_plan.get("recommended_lane") or "") == "discovery"
            ):
                scope = _apply_supply_discovery_scope(conn, scope, supply_plan)
            # Bounded weekend retrieval experiments never alter CRM send rules.
            scope = WEEKEND.configure(conn, scope)
            # Actual source results + downstream evidence determine the
            # bounded quality experiment, not optimistic source labels.
            scope = QG04.configure(conn, scope)
            # QG05 probes only the already-selected country/product and
            # never raises the QG04/provider query or candidate budget.
            scope = QG05.configure(conn, scope)
            # Only observed executed queries count as recent; never extend
            # country, product, research retries, or search provider budgets.
            scope = QG06.configure(conn, scope)
            # Local buyer-intent exploration only replaces an existing query
            # on verified zero-yield; approval and provider caps are preserved.
            scope = QG11.configure(conn, scope)
            source_pilot_cfg = (
                ((scope or {}).get("learning_overlay") or {}).get("source_pilot")
                if scope else None
            )
            if isinstance(source_pilot_cfg, dict) and source_pilot_cfg.get("enabled"):
                candidate_limit = min(candidate_limit, SPA04_SOURCE_CANDIDATE_CAP)
            if candidate_limit <= 0:
                result = {
                    "action": "discovery_backlog_full",
                    "selected": 0,
                    "stop_reason": "discovery_backlog_full",
                }
            elif not scope:
                result = {
                    "action": "source_exhausted",
                    "selected": 0,
                    "stop_reason": "source_exhausted",
                }
            elif scope.get("blocked"):
                result = {
                    "action": str(scope["blocked"]),
                    "selected": 0,
                    "active_run": scope.get("active_run"),
                    "stop_reason": None,
                }
            elif (scope_cooldown := P3_BUDGET.same_scope_backoff(
                conn, country=scope["country"],
                product_codes=scope["product_codes"],
            ))["active"]:
                result = {
                    "action": "discovery_scope_cooldown",
                    "selected": 0,
                    "stop_reason": "repeated_zero_yield_scope",
                    "cooldown": scope_cooldown,
                    "creates_outbound_drafts": False,
                }
            else:
                created = DISCOVERY_RUN.create_run(
                    conn,
                    product_codes=scope["product_codes"],
                    country=scope["country"],
                    candidate_limit=candidate_limit,
                    created_by="daily_acquisition",
                    acquisition_run_id=acquisition_run_id,
                    strategy_context=scope.get("learning_overlay"),
                )
                result = {
                    "action": "discovery_started",
                    "selected": candidate_limit,
                    "candidate_limit": candidate_limit,
                    "scope": scope,
                    "discovery_run_id": created["id"],
                    "stop_reason": None,
                    "creates_outbound_drafts": False,
                }
        finally:
            conn.close()
        if result.get("discovery_run_id"):
            DISCOVERY_WORKER.wake()

    elif lane == "discovery_cooldown":
        result = {
            "action": "discovery_cooldown",
            "selected": 0,
            "stop_reason": "zero_yield_backoff",
            "cooldown": discovery_backoff,
            "creates_outbound_drafts": False,
        }

    elif lane == "isolated_mail_outage_no_readonly_work":
        result = {
            "action": "isolated_mail_outage_no_readonly_work",
            "selected": 0,
            "stop_reason": "mail_outage_readonly_idle",
            "creates_outbound_drafts": False,
        }

    else:
        result = {
            "action": "lane_not_enabled",
            "selected": 0,
            "lane": lane,
            "stop_reason": "outside_acquisition_policy",
        }

    _no_work = (
        result["action"]
        in {
            "discovery_cooldown",
            "discovery_scope_cooldown",
            "lane_not_enabled",
            "isolated_mail_outage_no_readonly_work",
        }
        or (
            int(result.get("selected") or 0) == 0
            and int(result.get("created") or 0) == 0
            and int(result.get("promoted") or 0) == 0
            and not result.get("discovery_run_id")
            and int(((result.get("application_enrichment") or {}).get("selected")) or 0) == 0
            and int(((result.get("trade_enrichment") or {}).get("selected")) or 0) == 0
        )
    )
    if _no_work:
        preview, run = _finish_no_work(
            initial, action=str(result["action"]),
            stop_reason=str(result.get("stop_reason") or "zero_yield_backoff"),
        )
    else:
        preview, run = _finish(
            runtime=runtime,
            action=str(result["action"]),
            stop_reason=result.get("stop_reason"),
        )
    return {
        "ok": True,
        "version": VERSION,
        "execution_enabled": True,
        "isolated_evidence_only": bool(isolated_evidence_only),
        **result,
        "supply_recovery": {
            "snapshot_state": (supply_snapshot or {}).get("state"),
            "plan": supply_plan,
            "overlay": supply_overlay,
        },
        "daily_run": run,
        "preview": preview,
        "safety": _safety(True),
    }
