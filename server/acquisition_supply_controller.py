"""SLO-03 advisory-only Acquisition Supply Recovery Planner.

The planner turns the SLO-01 read model into exactly one recommended recovery
lane. It never executes Discovery/Research/Promotion/Outbound work and never
mutates Source Registry or quality gates. SLO-04 is the only phase allowed to
feed this advisory back into Daily Acquisition execution.
"""
from __future__ import annotations

import datetime
import json
from typing import Any
from zoneinfo import ZoneInfo

import acquisition_supply_slo as SLO
import prospect_growth_readiness as GROWTH
import prospect_source_pilot as SOURCE_PILOT
import prospect_trade_enrichment as TRADE_ENRICHMENT
import prospect_trade_first_acquisition as TRADE_FIRST

VERSION = "acquisition-supply-recovery-planner-v1"
VALID_MAIN_LANES = {"research", "discovery", "none"}
FAILURE_KINDS = {"empty", "error"}


def _safe_json(raw: Any, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _parse_dt(raw: Any) -> datetime.datetime | None:
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.datetime.fromisoformat(text[:19])
        except ValueError:
            return None


def _local_now(snapshot: dict, as_of: datetime.datetime | None = None) -> datetime.datetime:
    timezone = str(snapshot.get("timezone") or "Asia/Shanghai")
    zone = ZoneInfo(timezone)
    if as_of is not None:
        if as_of.tzinfo is None:
            return as_of.replace(tzinfo=zone)
        return as_of.astimezone(zone)
    current_text = str((snapshot.get("checkpoint") or {}).get("current_time") or "")
    parsed = _parse_dt(current_text)
    if parsed:
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=zone)
        return parsed.astimezone(zone)
    return datetime.datetime.now(zone)


def _run_attempt_kind(raw: dict) -> str:
    import prospect_source_lifecycle_v3 as LIFE
    kind=LIFE.attempt_kind(raw)
    return "success" if kind in {"productive","success","partial_coverage"} else kind


def source_health(conn, snapshot: dict, *, as_of: datetime.datetime | None = None) -> dict:
    """Derive ephemeral Source cooldown without touching Registry state."""
    policy = snapshot.get("policy") or {}
    empty_threshold = max(1, int(policy.get("source_empty_streak_cooldown") or 2))
    error_threshold = max(1, int(policy.get("source_error_streak_cooldown") or 2))
    cooldown_minutes = max(1, int(policy.get("source_cooldown_minutes") or 120))
    current = _local_now(snapshot, as_of=as_of)
    current_naive = current.replace(tzinfo=None)
    day_ago = current_naive - datetime.timedelta(hours=24)

    registry = {
        str(row["id"]): dict(row)
        for row in conn.execute(
            """SELECT *
                FROM discovery_source_registry
                WHERE is_enabled=1
                ORDER BY id""",
        )
    }
    attempts: dict[str, list[dict]] = {sid: [] for sid in registry}
    import database_access as DB_ACCESS
    rows = conn.execute(
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT id,status,started_at,completed_at,progress_json
               FROM discovery_runs
               WHERE status='completed' AND json_valid(progress_json)
                 AND json_type(progress_json,'$.source_pilot_stats') IS NOT NULL
                 AND COALESCE(completed_at,started_at)>=?
                 AND COALESCE(completed_at,started_at)<=?
               ORDER BY COALESCE(completed_at,started_at) DESC,id DESC""",
            pg="""SELECT id,status,started_at,completed_at,progress_json
               FROM discovery_runs
               WHERE status='completed' AND pg_input_is_valid(progress_json,'jsonb')
                 AND jsonb_typeof(progress_json::jsonb)='object'
                 AND (progress_json::jsonb->'source_pilot_stats') IS NOT NULL
                 AND COALESCE(completed_at,started_at)>=?
                 AND COALESCE(completed_at,started_at)<=?
               ORDER BY COALESCE(completed_at,started_at) DESC,id DESC""",
        ),
        ((current_naive-datetime.timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S"),
         current_naive.strftime("%Y-%m-%d %H:%M:%S"))
    ).fetchall()
    for row in rows:
        progress = _safe_json(row["progress_json"], {})
        stats = progress.get("source_pilot_stats") or {}
        if not isinstance(stats, dict):
            continue
        for source_id, raw in stats.items():
            source_id = str(source_id)
            if source_id not in attempts or not isinstance(raw, dict):
                continue
            kind=_run_attempt_kind(raw)
            if kind=="skipped":
                continue
            attempt_at = str(row["completed_at"] or row["started_at"] or "")
            attempts[source_id].append({
                "run_id": row["id"],
                "run_status": row["status"],
                "attempt_at": attempt_at,
                "kind": kind,
                "candidate_created": int(raw.get("candidate_created") or 0),
                "fetched": int(raw.get("fetched") or 0),
                "identity_extracted": int(raw.get("identity_extracted") or 0),
                "errors": [str(x)[:240] for x in (raw.get("errors") or []) if str(x).strip()],
            })

    sources = []
    for source_id, reg in registry.items():
        history = attempts.get(source_id) or []
        readiness=SOURCE_PILOT.source_readiness(reg)
        empty_streak = 0
        error_streak = 0
        for attempt in history:
            if attempt["kind"] == "empty":
                if error_streak:
                    break
                empty_streak += 1
            else:
                break
        for attempt in history:
            if attempt["kind"] == "error":
                if empty_streak:
                    break
                error_streak += 1
            else:
                break

        recent = []
        for attempt in history:
            dt = _parse_dt(attempt.get("attempt_at"))
            if dt and dt.tzinfo is not None:
                dt = dt.astimezone(ZoneInfo(str(snapshot.get("timezone") or "Asia/Shanghai"))).replace(tzinfo=None)
            if dt and dt >= day_ago:
                recent.append(attempt)
        failure_24h = sum(1 for x in recent if x["kind"] in FAILURE_KINDS)
        candidate_24h = sum(int(x.get("candidate_created") or 0) for x in recent)

        cooldown_reason = None
        if error_streak >= error_threshold:
            cooldown_reason = "consecutive_source_errors"
        elif empty_streak >= empty_threshold:
            cooldown_reason = "consecutive_empty_runs"

        cooldown_until = None
        in_cooldown = False
        if cooldown_reason and history:
            last_dt = _parse_dt(history[0].get("attempt_at"))
            if last_dt:
                if last_dt.tzinfo is not None:
                    last_dt = last_dt.astimezone(ZoneInfo(str(snapshot.get("timezone") or "Asia/Shanghai"))).replace(tzinfo=None)
                cooldown_dt = last_dt + datetime.timedelta(minutes=cooldown_minutes)
                cooldown_until = cooldown_dt.strftime("%Y-%m-%d %H:%M:%S")
                in_cooldown = current_naive < cooldown_dt

        degraded = failure_24h >= 3 and candidate_24h == 0
        if in_cooldown:
            status = "cooldown"
        elif degraded:
            status = "degraded"
        elif history and history[0]["kind"] == "empty":
            status = "empty"
        elif history and history[0]["kind"] == "error":
            status = "error"
        elif history and history[0]["kind"] == "identity_unresolved":
            status = "identity_unresolved"
        elif history:
            status = "healthy"
        else:
            status = "unobserved"
        import prospect_source_lifecycle_v3 as LIFE
        lifecycle=LIFE.source_state(conn,source_id,reg.get("country") or "",as_of=current_naive)
        if not readiness["ready"] and status not in {"cooldown","degraded"}:
            status="not_ready"

        sources.append({
            "source_id": source_id,
            "source_name": reg.get("source_name") or source_id,
            "source_type": reg.get("source_type"),
            "country": reg.get("country"),
            "registry_crawl_health": reg.get("crawl_health"),
            "status": status,
            "eligible_now": readiness["ready"] and not lifecycle.get("active") and status not in {"cooldown", "degraded"},
            "readiness":readiness,"lifecycle":lifecycle,
            "empty_streak": empty_streak,
            "error_streak": error_streak,
            "failure_24h": failure_24h,
            "candidate_24h": candidate_24h,
            "cooldown_reason": cooldown_reason,
            "cooldown_until": cooldown_until,
            "last_attempt_at": history[0]["attempt_at"] if history else None,
            "last_attempt_kind": history[0]["kind"] if history else None,
            "recent_attempts": history[:5],
        })

    eligible = [x for x in sources if x["eligible_now"]]
    eligible.sort(key=lambda x: (str(x.get("last_attempt_at") or ""), x["source_id"]))
    sources.sort(key=lambda x: (0 if x["eligible_now"] else 1, str(x.get("last_attempt_at") or ""), x["source_id"]))
    return {
        "version": "source-recovery-health-v1",
        "advisory_only": True,
        "enabled_count": len(sources),
        "eligible_count": len(eligible),
        "cooldown_count": sum(1 for x in sources if x["status"] == "cooldown"),
        "degraded_count": sum(1 for x in sources if x["status"] == "degraded"),
        "selected_source_id": eligible[0]["source_id"] if eligible else None,
        "ordered_source_ids": [x["source_id"] for x in eligible],
        "sources": sources,
        "web_search_fallback_available": bool(
            (snapshot.get("source_paths") or {}).get("web_search_fallback_available", True)
        ),
        "mutates_registry": False,
    }


def effective_deficits(snapshot: dict) -> dict:
    daily = snapshot.get("deficits") or {}
    daily_action = daily.get("daily_acquisition") or {}
    quality = daily.get("quality_supply") or {}
    buffers = snapshot.get("buffer_status") or {}
    return {
        "daily_action": {k: max(0, int(v or 0)) for k, v in daily_action.items()},
        "quality": {k: max(0, int(v or 0)) for k, v in quality.items()},
        "buffers_below_floor": [
            key for key, row in buffers.items() if bool((row or {}).get("below_floor"))
        ],
        "buffer_target_gaps": {
            key: max(0, int((row or {}).get("target_gap") or 0))
            for key, row in buffers.items()
        },
    }


def _action(
    *,
    stage: str,
    lane: str,
    action: str,
    label: str,
    reason: str,
    source_id: str | None = None,
    provider: str | None = None,
    sidecar: str | None = None,
    manual_start_required: bool = False,
) -> dict:
    if lane not in VALID_MAIN_LANES:
        raise ValueError(f"invalid recovery lane: {lane}")
    return {
        "recovery_stage": stage,
        "recommended_lane": lane,
        "recommended_action": action,
        "action_label": label,
        "reason": reason,
        "source_id": source_id,
        "provider": provider,
        "sidecar": sidecar,
        "manual_start_required": manual_start_required,
    }


def _build_plan(
    snapshot: dict,
    *,
    sources: dict,
    trade_queue: dict,
    trade_first: dict,
    growth: dict,
) -> dict:
    policy = snapshot.get("policy") or {}
    inventory = snapshot.get("inventory") or {}
    buffers = snapshot.get("buffer_status") or {}
    metrics = snapshot.get("metrics") or {}
    quality_metrics = metrics.get("quality_supply") or {}
    deficits = effective_deficits(snapshot)
    quality_deficits = deficits["quality"]
    action_deficits = deficits["daily_action"]
    research_ready = int(inventory.get("research_ready") or 0)
    buyer_evidence = int(inventory.get("buyer_evidence") or 0)
    application_ready_today = int(quality_metrics.get("application_ready") or 0)
    purchase_verified_today = int(quality_metrics.get("purchase_verified") or 0)
    source_id = sources.get("selected_source_id")
    selected_source = next(
        (
            row for row in (sources.get("sources") or [])
            if str(row.get("source_id") or "") == str(source_id or "")
        ),
        {},
    )
    source_tier = str(selected_source.get("portfolio_tier") or "")
    web_fallback = bool(sources.get("web_search_fallback_available"))

    if not policy.get("enabled", True) or str(snapshot.get("state") or "") == "PAUSED":
        action = _action(
            stage="HOLD", lane="none", action="none", label="保持暂停",
            reason="Supply SLO 已暂停；Planner 不建议执行任何获客动作。",
        )
    elif str(snapshot.get("state") or "") == "DEGRADED" and not (snapshot.get("system_health") or {}).get("healthy", True):
        action = _action(
            stage="HOLD", lane="none", action="none", label="等待系统恢复",
            reason="Worker / Orchestrator 健康状态异常；先恢复执行基础设施，不创建第二个 Worker 或 Discovery Run。",
        )
    elif (
        quality_deficits.get("development_ready", 0) > 0
        and buyer_evidence > 0
        and research_ready > 0
    ):
        action = _action(
            stage="R0", lane="research", action="development_ready_research",
            label="Research / Contact Evidence",
            reason="可开发潜客目标未达，但已有 Buyer Evidence 库存；优先补 Application / Contact / Product Evidence。",
        )
    elif (
        quality_deficits.get("buyer_icp", 0) > 0
        and research_ready > 0
    ):
        action = _action(
            stage="R0", lane="research", action="buyer_icp_research",
            label="Research",
            reason="Buyer ICP 目标未达且 Research-ready 库存充足；先研究已有候选，不继续堆 raw prospect。",
        )
    elif (
        quality_deficits.get("application_ready", 0) > 0
        and buyer_evidence > 0
        and research_ready > 0
    ):
        action = _action(
            stage="R0", lane="research", action="hq03_application_research",
            label="HQ-03 Evidence",
            reason="Application Ready 目标未达且已有 Buyer ICP / Evidence 库存；优先补应用和产品证据。",
        )
    elif (
        int((trade_queue or {}).get("count") or 0) > 0
        and application_ready_today > 0
        and purchase_verified_today == 0
    ):
        action = _action(
            stage="R3", lane="research", action="trade_evidence_enrichment",
            label="DS-08 Trade Enrichment",
            reason="已有 Application Ready 候选且存在可 enrichment 队列；建议在 Research lane 内补 Purchase Evidence。",
            sidecar="trade_enrichment",
        )
    elif (
        bool((buffers.get("research_ready") or {}).get("below_floor"))
        or bool((buffers.get("discovery_backlog") or {}).get("below_floor"))
        or (
            action_deficits.get("discovered", 0) > 0
            and int(inventory.get("discovery_backlog") or 0)
                < int((buffers.get("discovery_backlog") or {}).get("target") or 0)
        )
    ):
        if source_id:
            action = _action(
                stage="R1", lane="discovery", action="refill_research_buffer",
                label="Source Discovery",
                reason=(
                    "Research / Discovery Buffer 低于供给目标；建议从当前可用且通过 Portfolio "
                    f"Advisory 的 Source 补充候选{('（'+source_tier+'）') if source_tier else ''}。"
                ),
                source_id=source_id,
                provider="pilot_source",
            )
        elif web_fallback:
            action = _action(
                stage="R2", lane="discovery", action="web_search_fallback",
                label="Web Search Fallback",
                reason="Pilot Source 当前均处于 cooldown / degraded；建议使用永久保留的 Web Search fallback。",
                provider="web_search",
            )
        elif bool(trade_first.get("pilot_ready")):
            action = _action(
                stage="R4", lane="none", action="trade_first_pilot",
                label="Trade-first Pilot",
                reason="常规 Source/Fallback 不可用且 Trade-first Gate 已成熟；只能人工启动 bounded pilot。",
                provider="trade_first",
                manual_start_required=True,
            )
        elif bool((growth.get("lookalike") or {}).get("ready")):
            action = _action(
                stage="R5", lane="none", action="lookalike_seed_expansion",
                label="Lookalike Expansion",
                reason="常规供给路径不可用且 Lookalike maturity gate 已成熟；仍需后续 runtime 显式启用。",
                provider="lookalike",
                manual_start_required=True,
            )
        else:
            action = _action(
                stage="HOLD", lane="none", action="supply_starvation",
                label="供给路径不足",
                reason="没有健康 Pilot Source / Web Search fallback，且 Trade-first / Lookalike maturity gate 未解锁；不能降低质量门槛补量。",
            )
    elif action_deficits.get("researched", 0) > 0 and research_ready > 0:
        action = _action(
            stage="R0", lane="research", action="daily_research_deficit",
            label="Research",
            reason="今日 Research 仍有缺口且现有研究库存充足。",
        )
    else:
        action = _action(
            stage="MAINTAIN", lane="none", action="maintain",
            label="维持当前节奏",
            reason="当前 Supply Buffer 与质量供给没有需要 Recovery Planner 介入的缺口。",
        )

    escalation_chain = [
        {"stage": "R0", "name": "Existing Inventory / HQ-03", "available": research_ready > 0 or buyer_evidence > 0},
        {"stage": "R1", "name": "Pilot Source", "available": bool(source_id)},
        {"stage": "R2", "name": "Web Search Fallback", "available": web_fallback},
        {"stage": "R3", "name": "DS-08 Trade Enrichment", "available": int((trade_queue or {}).get("count") or 0) > 0},
        {"stage": "R4", "name": "Trade-first", "available": bool(trade_first.get("pilot_ready")), "manual_start_required": True},
        {"stage": "R5", "name": "Lookalike", "available": bool((growth.get("lookalike") or {}).get("ready")), "manual_start_required": True},
    ]

    return {
        "version": VERSION,
        "phase": "SLO-03",
        "mode": "advisory_only",
        **action,
        "effective_deficits": deficits,
        "source_recovery": sources,
        "portfolio_advisory": {
            "enabled": bool(sources.get("portfolio_advisory")),
            "selected_source_id": source_id,
            "selected_tier": source_tier or None,
            "ordered_source_ids": sources.get("ordered_source_ids") or [],
            "skipped_source_ids": sources.get("portfolio_skipped_source_ids") or [],
            "scaled_allocation_enabled": False,
        },
        "trade_enrichment": {
            "queue_count": int((trade_queue or {}).get("count") or 0),
            "max_batch": int(((trade_queue or {}).get("rules") or {}).get("max_batch") or 0),
            "advisory_only": True,
        },
        "trade_first": {
            "status": trade_first.get("status"),
            "pilot_ready": bool(trade_first.get("pilot_ready")),
            "blocked_by": trade_first.get("blocked_by") or [],
        },
        "lookalike": {
            "status": (growth.get("lookalike") or {}).get("status"),
            "ready": bool((growth.get("lookalike") or {}).get("ready")),
        },
        "timing": {
            "status": (growth.get("timing") or {}).get("status"),
            "ready": bool((growth.get("timing") or {}).get("ready")),
        },
        "escalation_chain": escalation_chain,
        "one_lane_per_cycle": True,
        "safety": {
            "advisory_only": True,
            "executes_lane": False,
            "creates_second_worker": False,
            "starts_discovery": False,
            "runs_research": False,
            "runs_trade_enrichment": False,
            "promotes_candidates": False,
            "creates_customer": False,
            "creates_task": False,
            "creates_outbox": False,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
            "changes_quality_gates": False,
            "changes_source_registry": False,
            "auto_disable_source": False,
            "paid_provider_auto_enable": False,
            "web_search_fallback_locked": True,
            "trade_first_gate_respected": True,
            "lookalike_gate_respected": True,
            "portfolio_advisory_only": True,
        },
    }


def plan(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    supply_snapshot: dict | None = None,
) -> dict:
    snapshot = supply_snapshot or SLO.snapshot(conn, runtime=runtime, as_of=as_of)
    base_sources = source_health(conn, snapshot, as_of=as_of)
    # Lazy imports avoid a module-level cycle: the portfolio read model reuses
    # this module's source_health() as its operational-health input.
    import prospect_source_portfolio_acceptance as PORTFOLIO
    import prospect_source_portfolio_advisory as PORTFOLIO_ADVISORY
    portfolio = PORTFOLIO.calculate(
        conn,
        supply_snapshot=snapshot,
        source_health_model=base_sources,
    )
    sources = PORTFOLIO_ADVISORY.apply(base_sources, portfolio)
    trade_queue = TRADE_ENRICHMENT.queue(conn, limit=10)
    trade_first = TRADE_FIRST.calculate(conn)
    growth = GROWTH.calculate(conn)
    return _build_plan(
        snapshot,
        sources=sources,
        trade_queue=trade_queue,
        trade_first=trade_first,
        growth=growth,
    )
