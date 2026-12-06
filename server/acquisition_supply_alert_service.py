"""SLO-05 Acquisition Supply alerts and safe auto-recovery.

This service monitors supply health without creating another acquisition worker.
It may only:
- wake the existing Discovery worker for an already-pending run;
- rely on SLO-04 / Orchestrator Supervisor for normal recovery;
- create/resolve durable CRM notifications.

It never starts a second Discovery run, changes quality gates, approves, schedules
or sends outbound messages.
"""
from __future__ import annotations

import datetime
import os
from typing import Any
from zoneinfo import ZoneInfo

from db import now_str
import acquisition_supply_slo as SLO
import acquisition_supply_controller as SUPPLY_CONTROLLER
import acquisition_supply_history as SUPPLY_HISTORY
import acquisition_quality_transition as QUALITY_TRANSITION
import prospect_source_roi_observation as SOURCE_ROI_OBSERVATION
import daily_acquisition_controller as DAILY_ACQ_CONTROLLER
import daily_acquisition_service as DAILY_ACQ
import notification_service as NS
import prospect_discovery_worker as DISCOVERY_WORKER

VERSION = "acquisition-supply-alerts-v1"
PREFIX = "acquisition-supply:"
PUSH_KINDS = {
    "acquisition_supply_stalled": "p1",
    "acquisition_supply_starvation": "p1",
    "acquisition_quality_starvation": "needs_human",
}


def _parse_dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.datetime.fromisoformat(text[:19])
        except ValueError:
            return None


def _local_now(supply: dict, as_of: datetime.datetime | None = None) -> datetime.datetime:
    zone = ZoneInfo(str(supply.get("timezone") or "Asia/Shanghai"))
    if as_of is not None:
        if as_of.tzinfo is None:
            return as_of.replace(tzinfo=zone)
        return as_of.astimezone(zone)
    raw = str((supply.get("checkpoint") or {}).get("current_time") or "")
    parsed = _parse_dt(raw)
    if parsed:
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=zone)
        return parsed.astimezone(zone)
    return datetime.datetime.now(zone)


def _minutes_since(value: Any, current: datetime.datetime) -> float | None:
    dt = _parse_dt(value)
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=current.tzinfo)
    else:
        dt = dt.astimezone(current.tzinfo)
    return max(0.0, (current - dt).total_seconds() / 60.0)


def _latest_daily_row(conn, business_date: str, timezone: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM acquisition_daily_runs
           WHERE business_date=? AND timezone=?""",
        (business_date, timezone),
    ).fetchone()
    return dict(row) if row else None


def _latest_orchestrator_row(conn) -> dict | None:
    row = conn.execute(
        """SELECT id,status,started_at,finished_at,updated_at,error,stopped_after
           FROM worker_orchestrator_runs
           ORDER BY started_at DESC,id DESC LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None


def _active_discovery_row(conn) -> dict | None:
    row = conn.execute(
        """SELECT id,status,started_at,completed_at,progress_json,error,created_by
           FROM discovery_runs
           WHERE status IN ('pending','running')
           ORDER BY started_at,id LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None


def _quality_starvation_history(conn, *, current_day: str) -> dict[str, Any]:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT business_date,target_discovered,actual_discovered,status
               FROM acquisition_daily_runs
               WHERE business_date<?
               ORDER BY business_date DESC
               LIMIT 6""",
            (current_day,),
        )
    ]
    qualifying = []
    for row in rows:
        target = int(row.get("target_discovered") or 0)
        actual = int(row.get("actual_discovered") or 0)
        if target <= 0 or actual < target:
            continue
        quality = SLO.quality_metrics(conn, day=str(row["business_date"]))
        qualifying.append({
            "business_date": row["business_date"],
            "target_discovered": target,
            "actual_discovered": actual,
            "buyer_icp": int(quality.get("buyer_icp") or 0),
        })
        if len(qualifying) >= 2:
            break
    starved = len(qualifying) >= 2 and all(x["buyer_icp"] == 0 for x in qualifying[:2])
    return {"triggered": starved, "days": qualifying[:2]}


def _issue(
    *,
    code: str,
    kind: str,
    level: str,
    title: str,
    body: str,
    dedupe_key: str,
    requires_human: bool,
    auto_recovery: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "kind": kind,
        "level": level,
        "title": title,
        "body": body,
        "dedupe_key": dedupe_key,
        "requires_human": requires_human,
        "iphone_push": bool(requires_human and kind in PUSH_KINDS),
        "push_category": PUSH_KINDS.get(kind),
        "auto_recovery": auto_recovery,
        "details": details or {},
    }


def evaluate(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    supply_snapshot: dict | None = None,
    recovery_plan: dict | None = None,
    execution_overlay: dict | None = None,
    history_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    daily = None
    if supply_snapshot is None:
        daily = DAILY_ACQ.preview(conn, runtime=runtime, as_of=as_of)
        supply_snapshot = SLO.snapshot(
            conn, runtime=runtime, as_of=as_of, daily_snapshot=daily
        )
    if recovery_plan is None:
        recovery_plan = SUPPLY_CONTROLLER.plan(
            conn, runtime=runtime, as_of=as_of, supply_snapshot=supply_snapshot
        )
    if execution_overlay is None:
        if daily is None:
            daily = DAILY_ACQ.preview(conn, runtime=runtime, as_of=as_of)
        execution_overlay = DAILY_ACQ_CONTROLLER._effective_supply_lane(
            daily, recovery_plan
        )

    supply = supply_snapshot
    plan = recovery_plan
    overlay = execution_overlay
    if history_context is not None:
        history_context["supply_snapshot"] = supply
        history_context["recovery_plan"] = plan
    policy = supply.get("policy") or {}
    current = _local_now(supply, as_of=as_of)
    business_date = str(supply.get("business_date") or current.date().isoformat())
    timezone = str(supply.get("timezone") or "Asia/Shanghai")
    stall_minutes = max(5, int(policy.get("controller_stall_minutes") or 30))
    checkpoint_ratio = float((supply.get("checkpoint") or {}).get("reached", {}).get("ratio") or 0.0)
    issues: list[dict[str, Any]] = []

    daily_row = _latest_daily_row(conn, business_date, timezone)
    latest_orc = _latest_orchestrator_row(conn)
    active_discovery = _active_discovery_row(conn)

    # 1) Stalled: only when there is executable recovery work, or a Discovery run
    # itself has remained active beyond the stall threshold.
    stalled_reasons = []
    selected_lane = str((overlay or {}).get("selected_lane") or "")
    if selected_lane in {"research", "discovery"} and str(supply.get("state") or "") in {
        "AT_RISK", "DEFICIT", "DEGRADED"
    }:
        last = (daily_row or {}).get("updated_at") or (daily_row or {}).get("started_at")
        age = _minutes_since(last, current)
        if checkpoint_ratio > 0 and (age is None or age >= stall_minutes):
            stalled_reasons.append(
                f"Supply Recovery 可执行 {selected_lane}，但最近 Daily Acquisition 更新已超过 {stall_minutes} 分钟"
            )

    if active_discovery and active_discovery.get("status") == "running":
        age = _minutes_since(active_discovery.get("started_at"), current)
        if age is not None and age >= stall_minutes:
            stalled_reasons.append(
                f"Discovery Run {active_discovery['id']} 已运行约 {int(age)} 分钟，超过停滞阈值"
            )

    background_expected = os.environ.get("CRM_ORCHESTRATOR_ENABLED", "0").strip().lower() in {"1","true","yes"}
    if background_expected and checkpoint_ratio > 0:
        if runtime is not None and not runtime.get("background_running"):
            stalled_reasons.append("Orchestrator 配置为自动运行，但后台线程当前未运行")
        elif runtime is None and latest_orc:
            age = _minutes_since(latest_orc.get("updated_at") or latest_orc.get("finished_at"), current)
            if age is not None and age >= max(stall_minutes, 30):
                stalled_reasons.append(f"Orchestrator 最近状态已超过 {int(age)} 分钟未更新")

    if stalled_reasons:
        issues.append(_issue(
            code="stalled",
            kind="acquisition_supply_stalled",
            level="P1",
            title="自动获客执行停滞",
            body="；".join(stalled_reasons) + "。系统不会启动第二个 Worker；需要检查 Orchestrator / Discovery Worker 状态。",
            dedupe_key=f"{PREFIX}stalled",
            requires_human=True,
            auto_recovery="orchestrator_supervisor_then_human",
            details={"reasons": stalled_reasons, "selected_lane": selected_lane},
        ))

    # 2) Supply starvation.
    buffers = supply.get("buffer_status") or {}
    source_recovery = plan.get("source_recovery") or {}
    discovery_low = bool((buffers.get("discovery_backlog") or {}).get("below_floor"))
    research_low = bool((buffers.get("research_ready") or {}).get("below_floor"))
    no_source = int(source_recovery.get("eligible_count") or 0) <= 0
    no_web = not bool(source_recovery.get("web_search_fallback_available", True))
    if discovery_low and research_low and no_source and no_web:
        issues.append(_issue(
            code="starvation",
            kind="acquisition_supply_starvation",
            level="P1",
            title="自动获客库存即将耗尽",
            body="Discovery 与 Research Buffer 同时低于安全线，且当前没有可用 Pilot Source 或 Web Search fallback。系统不会降低 Buyer / Quality Gate。",
            dedupe_key=f"{PREFIX}starvation",
            requires_human=True,
            auto_recovery="blocked_no_safe_supply_path",
            details={"discovery_low": True, "research_low": True},
        ))

    # 3) Two prior productive days with zero Buyer ICP => source/ICP quality problem.
    quality_history = _quality_starvation_history(conn, current_day=business_date)
    if quality_history["triggered"]:
        labels = ", ".join(str(x["business_date"]) for x in quality_history["days"])
        issues.append(_issue(
            code="quality_starvation",
            kind="acquisition_quality_starvation",
            level="P2",
            title="连续有发现量，但没有 Buyer ICP",
            body=f"最近两个达到 Discovery 目标的业务日（{labels}）Buyer ICP 都为 0。继续加搜索次数意义不大，需要人工检查 Source mix / ICP / targeting。",
            dedupe_key=f"{PREFIX}quality-starvation",
            requires_human=True,
            auto_recovery="human_tuning_required",
            details=quality_history,
        ))

    # 4) Degraded Source. SLO-04 can normally route around it.
    for source in source_recovery.get("sources") or []:
        if str(source.get("status") or "") != "degraded":
            continue
        sid = str(source.get("source_id") or "")
        alternatives = int(source_recovery.get("eligible_count") or 0) > 0 or bool(
            source_recovery.get("web_search_fallback_available", True)
        )
        issues.append(_issue(
            code="source_degraded",
            kind="acquisition_source_degraded",
            level="P2",
            title=f"获客数据源持续异常：{source.get('source_name') or sid}",
            body=(
                f"{sid} 在 24 小时内失败 {int(source.get('failure_24h') or 0)} 次且没有产生候选。"
                + (" SLO-04 会自动绕过该 Source 并使用其它 Source / Web Search fallback。" if alternatives else " 当前没有安全 fallback，需要人工处理。")
            ),
            dedupe_key=f"{PREFIX}source-degraded:{sid}",
            requires_human=not alternatives,
            auto_recovery="source_fallback_active" if alternatives else "blocked_no_fallback",
            details=source,
        ))

    # 5) Evidence bottleneck. Alert after meaningful checkpoint progress, or when
    # today's research capacity is already exhausted.
    quality = (supply.get("metrics") or {}).get("quality_supply") or {}
    qtargets = (supply.get("targets") or {}).get("quality_supply") or {}
    inventory = supply.get("inventory") or {}
    buyer_pool = int(inventory.get("buyer_evidence") or 0)
    buyer_pool_target = int((buffers.get("buyer_evidence") or {}).get("target") or 0)
    app_actual = int(quality.get("application_ready") or 0)
    app_target = int(qtargets.get("application_ready") or 0)
    cap_blocked = str((overlay or {}).get("reason") or "") in {
        "research_cap_or_backlog_blocked",
        "research_quality_cap_blocks_research",
        "research_quality_cap_blocks_discovery",
        "research_quality_cap_waiting",
    }
    daily_metrics = (supply.get("metrics") or {}).get("daily_acquisition") or {}
    daily_targets = (supply.get("targets") or {}).get("daily_acquisition") or {}
    discovered_actual = int(daily_metrics.get("discovered") or 0)
    discovered_target = int(daily_targets.get("discovered") or 0)
    conversion_counts = {
        "qualified": int(daily_metrics.get("qualified") or 0),
        "promoted": int(daily_metrics.get("promoted") or 0),
        "first_touch_drafts": int(daily_metrics.get("first_touch_drafts") or 0),
    }
    conversion_stalled = bool(
        cap_blocked
        and discovered_target > 0
        and discovered_actual >= discovered_target
        and not any(conversion_counts.values())
    )
    if (
        (
            buyer_pool >= max(1, buyer_pool_target)
            and app_actual < app_target
            and (checkpoint_ratio >= 0.60 or cap_blocked)
        )
        or conversion_stalled
    ):
        issues.append(_issue(
            code="evidence_bottleneck",
            kind="acquisition_evidence_bottleneck",
            level="P2",
            title="潜客证据研究 / 商业转化出现瓶颈",
            body=(
                f"Buyer Evidence 库存 {buyer_pool}，但今日 Application Ready 仅 {app_actual}/{app_target}。"
                + (
                    f" 今日发现量 {discovered_actual}/{discovered_target}，Research hard cap 已到，但合格/晋升/首触达草稿均为 0。系统应优先等待下个容量窗口并消化现有证据，不继续堆 raw prospect。"
                    if conversion_stalled else
                    " 今日 Research hard cap 已到，系统会等待下一个容量窗口，不会突破上限。"
                    if cap_blocked else
                    " SLO-04 会优先 Research / HQ-03，而不是继续堆 raw prospect。"
                )
            ),
            dedupe_key=f"{PREFIX}evidence-bottleneck",
            requires_human=False,
            auto_recovery="deferred_until_capacity_window" if cap_blocked else "slo04_research_active",
            details={
                "buyer_evidence": buyer_pool,
                "application_ready": app_actual,
                "application_target": app_target,
                "commercial_conversion_stalled": conversion_stalled,
                "daily_discovered": discovered_actual,
                "daily_discovered_target": discovered_target,
                "daily_conversion": conversion_counts,
            },
        ))

    counts = {
        "P1": sum(1 for x in issues if x["level"] == "P1"),
        "P2": sum(1 for x in issues if x["level"] == "P2"),
        "requires_human": sum(1 for x in issues if x["requires_human"]),
        "iphone_push": sum(1 for x in issues if x["iphone_push"]),
    }
    return {
        "version": VERSION,
        "phase": "SLO-05",
        "business_date": business_date,
        "checked_at": current.strftime("%Y-%m-%d %H:%M:%S%z"),
        "issues": issues,
        "counts": counts,
        "models": {
            "supply_state": supply.get("state"),
            "primary_deficit": supply.get("primary_deficit"),
            "recovery_stage": plan.get("recovery_stage"),
            "recommended_lane": plan.get("recommended_lane"),
            "effective_lane": overlay.get("selected_lane"),
            "effective_reason": overlay.get("reason"),
        },
        "safety": {
            "creates_second_worker": False,
            "starts_new_discovery_run": False,
            "changes_quality_gates": False,
            "changes_source_registry": False,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
        },
    }


def _safe_auto_recovery(conn, evaluation: dict) -> dict[str, Any]:
    actions = []
    row = _active_discovery_row(conn)
    worker = DISCOVERY_WORKER.status()
    if row and row.get("status") == "pending" and worker.get("thread_alive"):
        DISCOVERY_WORKER.wake()
        actions.append({
            "action": "wake_existing_discovery_worker",
            "run_id": row["id"],
            "created_new_run": False,
        })
    for issue in evaluation.get("issues") or []:
        if issue.get("code") == "source_degraded" and issue.get("auto_recovery") == "source_fallback_active":
            actions.append({"action": "covered_by_slo04_source_fallback", "source_id": issue["details"].get("source_id")})
        if issue.get("code") == "evidence_bottleneck" and issue.get("auto_recovery") == "slo04_research_active":
            actions.append({"action": "covered_by_slo04_research"})
    return {
        "attempted": bool(actions),
        "actions": actions,
        "new_worker_created": False,
        "new_discovery_run_created": False,
    }


def _persist_issue(conn, issue: dict) -> dict:
    existing = conn.execute(
        "SELECT * FROM crm_notifications WHERE dedupe_key=?",
        (issue["dedupe_key"],),
    ).fetchone()
    if existing and not int(existing["is_resolved"] or 0):
        return dict(existing)
    return NS.upsert_notification(
        conn,
        dedupe_key=issue["dedupe_key"],
        kind=issue["kind"],
        severity="error" if issue["level"] == "P1" else "warning",
        title=issue["title"],
        body=issue["body"],
    )


def reconcile(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    auto_recover: bool = True,
    daily_result: dict[str, Any] | None = None,
    defer_source_roi: bool = False,
) -> dict[str, Any]:
    history_context: dict[str, Any] = {}
    # A Discovery cooldown changed no business inventory. Its controller
    # already computed an authoritative Daily preview, SLO recovery plan and
    # selected lane in this same orchestrator cycle. Reuse those read models:
    # evaluate() would otherwise recompute Daily twice and replan the same
    # supply context, consuming seconds of the shared P0/P3 scheduler.
    recovered = (daily_result or {}).get("supply_recovery") or {}
    cached_daily = (daily_result or {}).get("preview") or {}
    cached_plan = recovered.get("plan") or {}
    cached_overlay = recovered.get("overlay") or {}
    _daily_action = str((daily_result or {}).get("action") or "")
    _daily_no_work = bool(daily_result) and (
        _daily_action in {
            "discovery_cooldown", "discovery_scope_cooldown",
            "research_quality_cap_reached", "discovery_backlog_full",
            "daily_target_met", "quality_below_threshold", "lane_not_enabled",
        }
        or (
            bool(_daily_action)
            and int((daily_result or {}).get("selected") or 0) == 0
            and int((daily_result or {}).get("created") or 0) == 0
            and int((daily_result or {}).get("promoted") or 0) == 0
            and not (daily_result or {}).get("discovery_run_id")
            and int((((daily_result or {}).get("application_enrichment") or {}).get("selected")) or 0) == 0
            and int((((daily_result or {}).get("trade_enrichment") or {}).get("selected")) or 0) == 0
        )
    )
    reuse = (
        _daily_no_work
        and isinstance(cached_daily, dict) and bool(cached_daily.get("inventory"))
        and isinstance(cached_plan, dict) and bool(cached_plan)
        and isinstance(cached_overlay, dict) and bool(cached_overlay)
    )
    if reuse:
        supply_snapshot = SLO.snapshot(
            conn, runtime=runtime, as_of=as_of, daily_snapshot=cached_daily
        )
        evaluation = evaluate(
            conn, runtime=runtime, as_of=as_of,
            supply_snapshot=supply_snapshot,
            recovery_plan=cached_plan,
            execution_overlay=cached_overlay,
            history_context=history_context,
        )
    else:
        evaluation = evaluate(
            conn, runtime=runtime, as_of=as_of,
            history_context=history_context,
        )
    recovery = _safe_auto_recovery(conn, evaluation) if auto_recover else {
        "attempted": False, "actions": [], "new_worker_created": False, "new_discovery_run_created": False
    }

    active_keys = set()
    created_or_reopened = 0
    for issue in evaluation["issues"]:
        active_keys.add(issue["dedupe_key"])
        before = conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",
            (issue["dedupe_key"],),
        ).fetchone()
        _persist_issue(conn, issue)
        if before is None or int(before["is_resolved"] or 0):
            created_or_reopened += 1

    open_rows = [
        dict(r) for r in conn.execute(
            """SELECT dedupe_key FROM crm_notifications
               WHERE dedupe_key LIKE ? AND is_resolved=0""",
            (PREFIX + "%",),
        )
    ]
    resolved = 0
    for row in open_rows:
        key = str(row["dedupe_key"])
        if key not in active_keys and NS.resolve_notification(conn, key):
            resolved += 1

    result = {
        **evaluation,
        "auto_recovery": recovery,
        "notifications": {
            "active": len(active_keys),
            "created_or_reopened": created_or_reopened,
            "resolved": resolved,
        },
    }
    conn.execute("SAVEPOINT acquisition_supply_history")
    try:
        history = SUPPLY_HISTORY.capture(
            conn,
            runtime=runtime,
            supply_snapshot=history_context.get("supply_snapshot"),
            recovery_plan=history_context.get("recovery_plan"),
            alerts=result,
            daily_result=daily_result,
            as_of=as_of,
        )
        conn.execute("RELEASE SAVEPOINT acquisition_supply_history")
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT acquisition_supply_history")
        conn.execute("RELEASE SAVEPOINT acquisition_supply_history")
        history = {
            "version": getattr(SUPPLY_HISTORY, "VERSION", None),
            "phase": "SLO-06",
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    result["history"] = history
    result["quality_transition"] = QUALITY_TRANSITION.capture(conn, now_str(), source="supply_reconcile", baseline_existing=not bool(conn.execute("SELECT 1 FROM prospect_quality_transitions LIMIT 1").fetchone()))
    if defer_source_roi:
        result["source_roi_observation"]={"version":SOURCE_ROI_OBSERVATION.VERSION,"available":False,"deferred":"separate_background_snapshot"}
        return result
    conn.execute("SAVEPOINT source_roi_observation")
    try:
        latest=conn.execute("SELECT MAX(updated_at) FROM source_roi_daily WHERE business_date=?",(str(result.get("business_date") or ""),)).fetchone()
        observed=now_str()
        prior=latest[0] if latest else None
        if prior and str(prior)>(datetime.datetime.fromisoformat(observed)-datetime.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"):
            source_roi_observation={"version":SOURCE_ROI_OBSERVATION.VERSION,"available":True,"deferred":"rolling_snapshot_cooldown","last_observed_at":prior}
        else:
            source_roi_observation = SOURCE_ROI_OBSERVATION.capture(conn,business_date=str(result.get("business_date") or ""),observed_at=observed)
        conn.execute("RELEASE SAVEPOINT source_roi_observation")
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT source_roi_observation")
        conn.execute("RELEASE SAVEPOINT source_roi_observation")
        source_roi_observation = {
            "version": getattr(SOURCE_ROI_OBSERVATION, "VERSION", None),
            "phase": "PRO-01/02",
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    result["source_roi_observation"] = source_roi_observation
    return result


def preview(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    supply_snapshot: dict | None = None,
    recovery_plan: dict | None = None,
    execution_overlay: dict | None = None,
) -> dict[str, Any]:
    return evaluate(
        conn,
        runtime=runtime,
        as_of=as_of,
        supply_snapshot=supply_snapshot,
        recovery_plan=recovery_plan,
        execution_overlay=execution_overlay,
    )
