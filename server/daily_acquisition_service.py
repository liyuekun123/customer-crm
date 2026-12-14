"""Daily Acquisition policy/read model and Daily Run state.

DA-01/02 established the read model. DA-03/04 added bounded Discovery,
research-only and Guard-clean Promotion. DA-05 may additionally prepare a limited
Email first-touch draft, but approval/scheduling/sending remain strictly manual.
"""
from __future__ import annotations

import datetime
import json
import math
import os
from typing import Any
from zoneinfo import ZoneInfo

from db import IdGen, now_str
import agent_work_service as AGENT_WORK
import prospect_inventory_v3 as INV
import approval_budget_service as APPROVAL
import prospect_discovery_settings as DISCOVERY_SETTINGS
import prospect_promotion_service as PROMOTION
import prospect_research_continuity as RESEARCH_CONTINUITY
import acquisition_provider_monitor as PROVIDER_MONITOR

VERSION = "daily-acquisition-v1"
PHASE = "DA-01+DA-05"
CONTROLLER_ENABLED = os.environ.get(
    "CRM_DAILY_ACQUISITION_ENABLED", "1"
).strip().lower() not in {"0", "false", "off", "no"}
SETTING_KEY = "daily_acquisition_v1"
DEFAULT_TIMEZONE = "Asia/Shanghai"

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "timezone": DEFAULT_TIMEZONE,
    "daily_discovered_target": 20,
    "daily_researched_target": 10,
    # The owner set a 50/day ceiling. This counts unique research inventory,
    # NOT Provider requests; keep the original source/quality/attempt guards.
    # An existing business-day run retains its frozen policy by design.
    "daily_research_hard_cap": 50,
    "daily_qualified_target": 5,
    "daily_promoted_target": 3,
    # Dynamic reservoir-proportional promotion quota (user-approved 2026-12-08):
    # effective_target = min(hard_cap, max(floor, ceil((promotable_backlog + promoted_today) * ratio)))
    # with smooth hourly release (00:00..20:00) and downstream backpressure throttle to floor.
    "daily_promoted_dynamic_enabled": False,
    "daily_promoted_floor": 5,
    "daily_promoted_reservoir_ratio": 0.15,
    "daily_promoted_hard_cap": 15,
    "daily_promoted_backpressure_in_flight_cap": 15,
    "daily_promoted_backpressure_approval_min_remaining": 3,
    "daily_promoted_pacing_end_hour": 20,
    "max_discovery_backlog": 40,
    "max_research_backlog": 20,
    "max_promotable_backlog": 10,
    "reserve_whatsapp_approval_slots": 2,
    "max_new_first_touch_whatsapp_drafts_per_day": 1,
    "prefer_email_first_touch": True,
    "allow_auto_whatsapp_draft": False,
    "allow_auto_linkedin": False,
}

TARGET_KEYS = {
    "discovered": "daily_discovered_target",
    "researched": "daily_researched_target",
    "qualified": "daily_qualified_target",
    "promoted": "daily_promoted_target",
}


def _json(raw: Any, default: dict) -> dict:
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, dict) else dict(default)
    except (TypeError, json.JSONDecodeError):
        return dict(default)


def _normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_POLICY)
    raw = raw or {}
    out.update({k: raw[k] for k in DEFAULT_POLICY if k in raw})

    int_keys = {
        "daily_discovered_target", "daily_researched_target", "daily_research_hard_cap",
        "daily_qualified_target", "daily_promoted_target",
        "daily_promoted_floor", "daily_promoted_hard_cap",
        "daily_promoted_backpressure_in_flight_cap",
        "daily_promoted_backpressure_approval_min_remaining",
        "daily_promoted_pacing_end_hour",
        "max_discovery_backlog",
        "max_research_backlog", "max_promotable_backlog",
        "reserve_whatsapp_approval_slots",
        "max_new_first_touch_whatsapp_drafts_per_day",
    }
    bool_keys = {
        "enabled", "prefer_email_first_touch", "allow_auto_whatsapp_draft",
        "allow_auto_linkedin", "daily_promoted_dynamic_enabled",
    }
    for key in int_keys:
        try:
            out[key] = max(0, int(out[key]))
        except (TypeError, ValueError):
            out[key] = int(DEFAULT_POLICY[key])
    for key in bool_keys:
        out[key] = bool(out[key])
    try:
        ratio_val = float(out.get("daily_promoted_reservoir_ratio", DEFAULT_POLICY["daily_promoted_reservoir_ratio"]))
    except (TypeError, ValueError):
        ratio_val = float(DEFAULT_POLICY["daily_promoted_reservoir_ratio"])
    out["daily_promoted_reservoir_ratio"] = round(min(0.5, max(0.0, ratio_val)), 4)
    out["daily_promoted_floor"] = max(1, int(out["daily_promoted_floor"] or 5))
    out["daily_promoted_hard_cap"] = max(out["daily_promoted_floor"], int(out["daily_promoted_hard_cap"] or 15))
    out["daily_promoted_backpressure_in_flight_cap"] = max(1, int(out["daily_promoted_backpressure_in_flight_cap"] or 15))
    out["daily_promoted_pacing_end_hour"] = max(1, min(24, int(out["daily_promoted_pacing_end_hour"] or 20)))
    out["daily_research_hard_cap"] = max(
        int(out["daily_researched_target"]), int(out["daily_research_hard_cap"])
    )
    tz = str(out.get("timezone") or DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(tz)
    except Exception:
        tz = DEFAULT_TIMEZONE
    out["timezone"] = tz
    # Retired email first-touch caps are never restored from frozen daily runs.
    out["email_first_touch_quantity_policy"] = "live_pending_approval_capacity_only"
    out["version"] = VERSION
    return out


def get_policy(conn,*,repository=None) -> dict[str, Any]:
    """Read the optional acquisition policy; absent/partial rows use safe defaults."""
    from daily_acquisition_repository import DailyAcquisitionRepository
    repo=repository or DailyAcquisitionRepository(conn)
    row=repo.setting(SETTING_KEY)
    raw = _json(row["value_json"], {}) if row else {}
    return _normalize_policy(raw)


def business_date(*, as_of: datetime.datetime | None = None, timezone: str = DEFAULT_TIMEZONE) -> str:
    zone = ZoneInfo(timezone)
    current = as_of or datetime.datetime.now(zone)
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone)
    else:
        current = current.astimezone(zone)
    return current.date().isoformat()


def _day_bounds(day: str) -> tuple[str, str]:
    start = datetime.datetime.fromisoformat(day + "T00:00:00")
    return start.strftime("%Y-%m-%d %H:%M:%S"), (
        start + datetime.timedelta(days=1)
    ).strftime("%Y-%m-%d %H:%M:%S")


def _count(conn, sql: str, args: tuple = ()) -> int:
    return int(conn.execute(sql, args).fetchone()[0])


def _system_activity_metrics(conn, day: str, policy: dict[str, Any],*,repository=None) -> dict[str, int]:
    from daily_acquisition_repository import DailyAcquisitionRepository
    repo=repository or DailyAcquisitionRepository(conn)
    start, end = _day_bounds(day)
    qualified_threshold = int(
        DISCOVERY_SETTINGS.get_core(conn,repository=repo).get("qualified_threshold") or 60
    )

    discovered = repo.acquisition_count("activity_discovered",*(start, end))
    researched = repo.acquisition_count("activity_researched",*(start, end))
    qualified = repo.acquisition_count("activity_qualified",*(start, end, qualified_threshold))
    promoted = repo.acquisition_count("activity_promoted",*(start, end))

    email_drafts = repo.acquisition_count("activity_email",*(start, end))
    whatsapp_drafts = repo.acquisition_count("activity_whatsapp",*(start, end))
    replies = repo.acquisition_count("activity_replies",*(start, end))
    opportunities = repo.acquisition_count("activity_opportunities",*(start, end))
    return {
        "discovered": discovered,
        "researched": researched,
        "qualified": qualified,
        "promoted": promoted,
        "first_touch_drafts": email_drafts + whatsapp_drafts,
        "email_drafts_created": email_drafts,
        "whatsapp_drafts_created": whatsapp_drafts,
        "replies_received": replies,
        "opportunities_created": opportunities,
    }


def _funnel_metrics(conn, day: str, policy: dict[str, Any],*,repository=None) -> dict[str, int]:
    """Daily Acquisition-owned funnel only.

    Manual/API Discovery and unrelated Agent Work remain visible in
    system_activity_metrics but must never be presented as automatic
    acquisition output.
    """
    from daily_acquisition_repository import DailyAcquisitionRepository
    repo=repository or DailyAcquisitionRepository(conn)
    start, end = _day_bounds(day)
    qualified_threshold = int(
        DISCOVERY_SETTINGS.get_core(conn,repository=repo).get("qualified_threshold") or 60
    )
    discovered = repo.acquisition_count("funnel_discovered",*(start, end))
    researched = repo.acquisition_count("funnel_researched",*(start, end))
    qualified = repo.acquisition_count("funnel_qualified",*(start, end, start, end, start, end, qualified_threshold))
    promoted = repo.acquisition_count("funnel_promoted",*(start, end))
    email_drafts = repo.acquisition_count("funnel_email",*(start, end))
    whatsapp_drafts = repo.acquisition_count("funnel_whatsapp",*(start, end))
    activity = _system_activity_metrics(conn, day, policy,repository=repo)
    return {
        "discovered": discovered,
        "researched": researched,
        "qualified": qualified,
        "promoted": promoted,
        "first_touch_drafts": email_drafts + whatsapp_drafts,
        "email_drafts_created": email_drafts,
        "whatsapp_drafts_created": whatsapp_drafts,
        # Replies/opportunities are downstream business outcomes rather than
        # controller actions; retain the all-Prospect view for these two KPIs.
        "replies_received": int(activity["replies_received"]),
        "opportunities_created": int(activity["opportunities_created"]),
    }


def _inventory(
    conn,
    *,
    triage_slots: int | None = None,
    new_slots: int | None = None,
    agent_snapshot: dict | None = None,
) -> dict[str, int]:
    # P1: frozen/on_hold prospects remain historical evidence and dedupe keys,
    # but do not consume capacity for executable new Discovery inventory.
    # Recoverable holds re-enter only through the existing evidence/due-date
    # guard; their old rows are never silently deleted or promoted.
    discovery_backlog = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE crm_customer_id IS NULL
             AND discovery_status IN ('discovered','qualified')""",
    )
    discovery_on_hold = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE crm_customer_id IS NULL AND discovery_status='on_hold'""",
    )
    # Research inventory means lanes the Agent can safely execute without
    # outbound contact. Besides contact/deep research this now includes bounded
    # review-triage, which converges exhausted/low-evidence backlog into reject,
    # verified gateway, short retry or low-frequency hold instead of human debt.
    agent_snapshot = agent_snapshot if agent_snapshot is not None else AGENT_WORK.queue_snapshot(limit=500)
    agent_counts = agent_snapshot.get("counts") or {}
    research_contacts = int(agent_counts.get("contacts") or 0)
    research_deep = int(agent_counts.get("deep_research") or 0)
    research_triage = int(agent_counts.get("review_triage") or 0)
    cached_verification = int(agent_counts.get("cached_channel_verification") or 0)
    # At least 75% of daily research quota remains reserved for higher-value
    # official evidence/contact research, rather than no-progress review triage.
    triage_executable = (
        research_triage if triage_slots is None
        else min(research_triage, max(0, int(triage_slots)))
    )
    new_raw_backlog = research_contacts + research_deep
    new_executable = (
        new_raw_backlog if new_slots is None
        else min(new_raw_backlog, max(0, int(new_slots)))
    )
    research_backlog = new_executable + triage_executable + cached_verification
    # Discovery intake capacity measures work that can actually occupy the
    # autonomous research/promotion lanes. Historical review-only, cooled-down
    # and evidence-exhausted candidates must not permanently exhaust this
    # buffer just because their persisted status is still 'discovered'.
    # Keep the full backlog separately for transparency and deduplication.
    # Queue projection sees at most 500 prospects. For a larger historical
    # inventory, count known executable entries plus an upper bound for the
    # unseen tail; never treat every old review/waiting row as executable.
    # The upper bound retains capacity safety without turning 501 mostly
    # inactive rows into a permanent acquisition halt.
    google_maps_open = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates pc
           JOIN discovery_runs dr ON dr.id = pc.discovery_run_id
           WHERE dr.created_by = 'google_maps_independent'
             AND pc.crm_customer_id IS NULL
             AND pc.discovery_status IN ('discovered','qualified')""",
    )
    if agent_snapshot.get("inventory_v3_full_coverage"):
        # Decouple daily_acquisition's discovery backlog from:
        # 1) google_maps_independent (which runs its own independent worker + backlog cap);
        # 2) legacy review_triage stock (which has its own isolated stock_cap research pool).
        active_ids={
            str(r["id"]) for r in conn.execute(
                """SELECT pc.id FROM prospect_candidates pc
                   LEFT JOIN discovery_runs dr ON dr.id = pc.discovery_run_id
                   WHERE pc.crm_customer_id IS NULL
                     AND pc.discovery_status IN ('discovered','qualified')
                     AND COALESCE(dr.created_by, '') != 'google_maps_independent'"""
            )
        }
        regular=active_ids & set(agent_snapshot.get("inventory_v3_active_executable_ids") or [])
        discovery_executable=len(regular)
    elif discovery_backlog > 500:
        executable_states = {
            "recommended", "gateway", "contacts", "deep_research",
            "cached_channel_verification",
        }
        visible_executable = sum(
            1 for item in agent_snapshot.get("auto") or []
            if str(item.get("state") or "") in executable_states
            or (str(item.get("state") or "") == "review_triage"
                and triage_executable > 0)
        )
        discovery_executable = min(
            max(0, discovery_backlog - google_maps_open),
            visible_executable + max(0, discovery_backlog - google_maps_open - 500),
        )
    else:
        active_ids = {
            str(row["id"]) for row in conn.execute(
                """SELECT pc.id FROM prospect_candidates pc
                   LEFT JOIN discovery_runs dr ON dr.id = pc.discovery_run_id
                    WHERE pc.crm_customer_id IS NULL
                      AND pc.discovery_status IN ('discovered','qualified')
                      AND COALESCE(dr.created_by, '') != 'google_maps_independent'"""
            )
        }
        executable_states = {
            "recommended","gateway","contacts","deep_research",
            "cached_channel_verification",
        }
        discovery_executable = len({
            str(item.get("source_ref") or "")
            for item in agent_snapshot.get("auto") or []
            if str(item.get("source_ref") or "") in active_ids
            and (
                str(item.get("state") or "") in executable_states
                or (
                    str(item.get("state") or "") == "review_triage"
                    and triage_executable > 0
                )
            )
        })

    from daily_acquisition_controller import _promotable_ids
    promotion_diagnostics={}
    promotable=len(_promotable_ids(conn,10000,diagnostics=promotion_diagnostics))

    first_touch=INV.first_touch_candidates(conn)
    first_touch_tasks=len(first_touch["tasks"])
    promoted_for_first_touch=len(first_touch["candidates"])
    first_touch_backlog = first_touch_tasks + promoted_for_first_touch
    plan=first_touch_capacity_plan(conn,first_touch=first_touch)
    executable=len(plan["tasks"])+len(plan["candidates"])
    return {
        "discovery_backlog": discovery_backlog,
        "discovery_google_maps_backlog": google_maps_open,
        "discovery_executable_backlog": discovery_executable,
        "discovery_waiting_review_backlog": max(0, discovery_backlog-discovery_executable),
        "discovery_on_hold": discovery_on_hold,
        "discovery_total_unpromoted": discovery_backlog + discovery_on_hold,
        "discovery_capacity_policy": "agent_executable_lanes_v2",
        "research_backlog": research_backlog,
        "research_contacts_backlog": research_contacts,
        "research_deep_backlog": research_deep,
        "research_triage_backlog": research_triage,
        "research_triage_executable_backlog": triage_executable,
        "research_review_backlog": int(agent_counts.get("review_backlog") or 0),
        "promotable_backlog": promotable,
        "promotion_guard_ready":promotion_diagnostics.get("guard_ready",promotable),
        "promotion_guard_errors":promotion_diagnostics.get("guard_errors",0),
        "first_touch_task_backlog": first_touch_tasks,
        "first_touch_promoted_backlog": promoted_for_first_touch,
        "first_touch_backlog": first_touch_backlog,
        "first_touch_executable_backlog": executable,
    }


def first_touch_capacity_plan(conn, *, first_touch=None, limit=None):
    """Shared read-only selector. Count current slots, not drafts per day.

    Batch size bounds a single tick, never the business day's output.
    Canonical writers recheck the actual owner and approval slot atomically.
    """
    inv=first_touch if first_touch is not None else INV.first_touch_candidates(conn)
    budget=APPROVAL.snapshot(conn)
    remaining=min(budget["remaining"]["email"],budget["remaining"]["total"])
    if limit is not None:remaining=min(remaining,max(0,int(limit)))
    configured=APPROVAL.CONFIG.enabled(conn)
    owner_room={}
    result={"tasks":[],"candidates":[]}
    for kind,table,key in (("tasks","tasks","customer_id"),("candidates","prospect_candidates","crm_customer_id")):
        for item in inv[kind]:
            if remaining<=0:return result
            row=conn.execute(f"SELECT {key} FROM {table} WHERE id=?",(item,)).fetchone()
            if not row:continue
            owner=APPROVAL.owner_for(conn,row[0]) if configured else None
            if configured and not APPROVAL.CONFIG.active_owner(conn,owner):continue
            if owner not in owner_room:
                check=APPROVAL.check(conn,"email",customer_id=row[0])
                owner_room[owner]=min(check["remaining"]["email"],check["remaining"]["total"]) if check["allowed"] else 0
            if owner_room[owner]>0:
                result[kind].append(item)
                owner_room[owner]-=1
                remaining-=1
    return result


def _business_pressure(conn, *, now_value: str | None = None) -> dict[str, int]:
    now_value = now_value or now_str()
    # Do not trust persisted prose inference for reply pressure: it is audit
    # metadata and may lag after an old Task is repurposed. Real reply work is
    # anchored by structured reply task types, or by the legacy reply marker.
    reply_pending = _count(
        conn,
        """SELECT COUNT(*) FROM tasks
           WHERE status='open'
             AND (
               task_type IN ('reply_review','reply_prepare_quote','reply_prepare_material')
               OR (COALESCE(task_type,'')='' AND COALESCE(note,'') LIKE '【客户新回复待处理】%')
             )""",
    )
    # A due Opportunity Task is business pressure only while no healthy outbound
    # flow has taken ownership. Once a linked Email/WhatsApp draft is genuinely
    # awaiting approval, approved, scheduled or dispatching, counting the source
    # Task again double-charges the same work and can unnecessarily pause DA.
    due_opportunity = _count(
        conn,
        """SELECT COUNT(*) FROM tasks t
           WHERE t.status='open' AND t.opportunity_id IS NOT NULL
             AND COALESCE(t.due_date,'')<>'' AND t.due_date<=?
             AND NOT EXISTS (
               SELECT 1 FROM email_outbox e
                WHERE e.task_id=t.id
                  AND e.status IN ('awaiting_approval','approved','scheduled','sending')
                  AND COALESCE(e.needs_attention,0)=0
             )
             AND NOT EXISTS (
               SELECT 1 FROM whatsapp_outbox w
                WHERE w.task_id=t.id
                  AND w.status IN ('awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
                  AND COALESCE(w.needs_attention,0)=0
             )""",
        (now_value,),
    )
    high_priority_human = _count(
        conn,
        """SELECT COUNT(*) FROM tasks
           WHERE status='open'
             AND priority='A'
             AND processing_state='needs_human'""",
    )
    outbound_attention = (
        _count(
            conn,
            """SELECT COUNT(*) FROM email_outbox
               WHERE needs_attention=1 AND status NOT IN ('sent','cancelled')""",
        )
        + _count(
            conn,
            """SELECT COUNT(*) FROM whatsapp_outbox
               WHERE needs_attention=1 AND status NOT IN ('sent','cancelled')""",
        )
    )
    total = reply_pending + due_opportunity + high_priority_human + outbound_attention
    return {
        "reply_pending": reply_pending,
        "due_opportunity_tasks": due_opportunity,
        "high_priority_needs_human": high_priority_human,
        "outbound_attention": outbound_attention,
        "total": total,
    }


def _system_health(runtime: dict[str, Any] | None) -> dict[str, Any]:
    if runtime is None:
        return {
            "evaluable": False,
            "healthy": True,
            "reasons": [],
            "note": "runtime status not supplied; no system-health block inferred",
        }
    reasons: list[str] = []
    if runtime.get("schema_ready") is False:
        reasons.append("schema_not_ready")
    if runtime.get("background_enabled") and not runtime.get("background_running"):
        reasons.append("orchestrator_not_running")
    last = runtime.get("last_run") or {}
    if last.get("status") == "failed":
        reasons.append("latest_orchestrator_run_failed")
    legacy = runtime.get("legacy_workers") or {}
    # Standalone passive inbox workers are expected when the orchestrator is
    # disabled. They conflict only with a concurrently enabled orchestrator.
    if runtime.get("background_enabled") and legacy.get("conflict_free") is False:
        reasons.append("legacy_worker_conflict")
    safety = runtime.get("safety") or {}
    if any(bool(safety.get(k)) for k in ("auto_approve", "auto_schedule", "auto_send", "linkedin_auto_message")):
        reasons.append("unsafe_outbound_capability")
    return {
        "evaluable": True,
        "healthy": not reasons,
        "reasons": reasons,
    }


def _research_yield_health(conn, day: str, productive: int) -> dict[str, Any]:
    """Detect repeated no-value research, independent of provider exit status."""
    import database_access as DB_ACCESS
    start, end = _day_bounds(day)
    attempted = _count(
        conn,
        DB_ACCESS.sql_for(
            conn,
            sqlite="""SELECT COUNT(DISTINCT json_extract(j.value,'$.item.source_ref'))
                FROM agent_work_runs aw, json_each(CASE WHEN json_valid(aw.result_json) AND json_type(aw.result_json)='object' THEN aw.result_json ELSE '{}' END,'$.results') j
                WHERE aw.actor='daily_acquisition' AND aw.started_at>=? AND aw.started_at<?
                  AND json_valid(j.value) AND json_type(j.value)='object'
                  AND COALESCE(json_extract(j.value,'$.item.source_ref'),'')<>''""",
            pg="""SELECT COUNT(DISTINCT j.value->'item'->>'source_ref')
                FROM agent_work_runs aw, LATERAL jsonb_array_elements(
                  CASE WHEN pg_input_is_valid(aw.result_json,'jsonb') AND jsonb_typeof(aw.result_json::jsonb)='object'
                       THEN CASE jsonb_typeof(aw.result_json::jsonb->'results')
                              WHEN 'array' THEN aw.result_json::jsonb->'results'
                              WHEN 'object' THEN (SELECT COALESCE(jsonb_agg(value ORDER BY key COLLATE "C"),'[]'::jsonb) FROM jsonb_each(aw.result_json::jsonb->'results'))
                              ELSE CASE WHEN (aw.result_json::jsonb->'results') IS NULL THEN '[]'::jsonb ELSE jsonb_build_array(aw.result_json::jsonb->'results') END
                            END
                       ELSE '[]'::jsonb
                  END
                ) AS j(value)
                WHERE aw.actor='daily_acquisition' AND aw.started_at>=? AND aw.started_at<?
                  AND jsonb_typeof(j.value)='object'
                  AND COALESCE(j.value->'item'->>'source_ref','')<>''""",
        ),
        (start, end),
    )
    alert = attempted >= 3 and productive == 0
    return {"attempted": attempted, "productive": productive,
            "yield_ratio": round(productive / attempted, 3) if attempted else None,
            "alert": alert,
            "reason": "research_zero_value_3_plus_candidates" if alert else None}


def _acquisition_capacity(policy: dict[str, Any], budget: dict[str, Any], metrics: dict[str, int]) -> dict[str, Any]:
    remaining = budget.get("remaining") or {}
    # No email daily ceiling, no email/total reserve. Actual configured
    # approval capacity is the only quantity constraint for email drafts.
    total = max(0, int(remaining.get("total") or 0))
    email = max(0, int(remaining.get("email") or 0))
    whatsapp = max(0, int(remaining.get("whatsapp") or 0) - int(policy["reserve_whatsapp_approval_slots"]))
    daily_whatsapp = max(
        0,
        int(policy["max_new_first_touch_whatsapp_drafts_per_day"])
        - int(metrics["whatsapp_drafts_created"]),
    )
    return {
        "usable_slots": {"total": total, "email": email, "whatsapp": whatsapp},
        "daily_remaining": {"email": None, "whatsapp": daily_whatsapp},
        "email_daily_limit_enabled": False,
        "email_approval_reserve": 0,
        "email_first_touch_allowed": total > 0 and email > 0,
        "whatsapp_first_touch_allowed": (
            bool(policy["allow_auto_whatsapp_draft"])
            and total > 0 and whatsapp > 0 and daily_whatsapp > 0
        ),
    }


def _deficits(policy: dict[str, Any], metrics: dict[str, int]) -> dict[str, int]:
    return {
        key: max(0, int(policy[target_key]) - int(metrics.get(key) or 0))
        for key, target_key in TARGET_KEYS.items()
    }


def _recent_in_flight_promotions(
    conn,
    *,
    as_of: datetime.datetime | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    window_hours: int = 72,
) -> int:
    """Count newly promoted customers (last 72h) still waiting for their first draft."""
    zone = ZoneInfo(timezone)
    current = as_of or datetime.datetime.now(zone)
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone)
    else:
        current = current.astimezone(zone)
    cutoff = (current - datetime.timedelta(hours=max(1, int(window_hours)))).strftime("%Y-%m-%d %H:%M:%S")
    try:
        row = conn.execute(
            """SELECT COUNT(DISTINCT t.customer_id)
                 FROM tasks t
                 JOIN customers c ON c.id = t.customer_id
                WHERE t.status = 'open'
                  AND COALESCE(c.excluded, 0) = 0
                  AND COALESCE(c.merged_into, '') = ''
                  AND c.source_primary IN ('Prospect Discovery', 'Hunter Discover AI')
                  AND t.task_type IN ('prospect_post_promotion_v3', 'first_touch')
                  AND COALESCE(c.created_at, '') >= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM email_outbox e
                       WHERE e.customer_id = t.customer_id
                         AND e.status IN ('awaiting_approval', 'approved', 'scheduled', 'sending', 'sent')
                  )""",
            (cutoff,),
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def compute_dynamic_promotion_plan(
    conn,
    *,
    policy: dict[str, Any],
    promoted_today: int,
    promotable_backlog: int,
    budget: dict[str, Any],
    as_of: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Compute reservoir-proportional dynamic daily promotion quota with smooth pacing & backpressure.

    Formula:
      pool_size = promotable_backlog + promoted_today
      uncapped_target = min(hard_cap, max(floor, ceil(pool_size * ratio)))
      effective_daily_target = floor if backpressure_active else uncapped_target
    Pacing:
      Releases smoothly across local hours 00:00..pacing_end_hour (default 20:00),
      never bursting the full day's quota at midnight.
    """
    promoted_done = max(0, int(promoted_today or 0))
    backlog_now = max(0, int(promotable_backlog or 0))
    static_target = max(0, int(policy.get("daily_promoted_target") or 0))
    if not policy.get("daily_promoted_dynamic_enabled"):
        rem = max(0, static_target - promoted_done)
        return {
            "enabled": False,
            "mode": "static",
            "floor": static_target,
            "hard_cap": static_target,
            "ratio": 0.0,
            "reservoir_backlog": backlog_now,
            "pool_size": backlog_now + promoted_done,
            "promoted_today": promoted_done,
            "uncapped_daily_target": static_target,
            "effective_daily_target": static_target,
            "released_target_now": static_target,
            "remaining_daily": rem,
            "remaining_released_now": rem,
            "backpressure_active": False,
            "backpressure_reasons": [],
            "in_flight_72h": 0,
            "pacing_hour": None,
            "pacing_end_hour": None,
        }

    floor = max(1, int(policy.get("daily_promoted_floor") or 5))
    hard_cap = max(floor, int(policy.get("daily_promoted_hard_cap") or 15))
    ratio = float(policy.get("daily_promoted_reservoir_ratio") or 0.15)
    pool_size = backlog_now + promoted_done
    raw_prop = math.ceil(pool_size * ratio) if ratio > 0 else floor
    uncapped_target = min(hard_cap, max(floor, raw_prop))

    tz_name = str(policy.get("timezone") or DEFAULT_TIMEZONE)
    zone = ZoneInfo(tz_name)
    current = as_of or datetime.datetime.now(zone)
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone)
    else:
        current = current.astimezone(zone)

    in_flight_cap = max(1, int(policy.get("daily_promoted_backpressure_in_flight_cap") or 15))
    min_approval_rem = max(0, int(policy.get("daily_promoted_backpressure_approval_min_remaining") or 3))
    in_flight_72h = _recent_in_flight_promotions(conn, as_of=current, timezone=tz_name)

    accounts = budget.get("accounts") or []
    if accounts:
        approval_congested = all(
            int((acc.get("remaining") or {}).get("email") or 0) <= min_approval_rem
            for acc in accounts
        )
    else:
        approval_congested = int((budget.get("remaining") or {}).get("email") or 0) <= min_approval_rem
    in_flight_congested = in_flight_72h >= in_flight_cap

    bp_reasons: list[str] = []
    if approval_congested:
        bp_reasons.append("approval_queue_near_cap")
    if in_flight_congested:
        bp_reasons.append(f"in_flight_72h_high:{in_flight_72h}>={in_flight_cap}")
    backpressure_active = bool(bp_reasons)

    effective_daily_target = floor if backpressure_active else uncapped_target

    end_hour = max(1, min(24, int(policy.get("daily_promoted_pacing_end_hour") or 20)))
    local_hour = int(current.hour)
    if local_hour >= end_hour:
        released_target_now = effective_daily_target
    else:
        fraction = min(1.0, (local_hour + 1) / float(end_hour))
        min_initial = min(2, effective_daily_target)
        released_target_now = min(
            effective_daily_target,
            max(min_initial, math.ceil(effective_daily_target * fraction)),
        )

    remaining_daily = max(0, effective_daily_target - promoted_done)
    remaining_released_now = max(0, released_target_now - promoted_done)

    return {
        "enabled": True,
        "mode": "dynamic_reservoir_v1",
        "floor": floor,
        "hard_cap": hard_cap,
        "ratio": ratio,
        "reservoir_backlog": backlog_now,
        "pool_size": pool_size,
        "promoted_today": promoted_done,
        "uncapped_daily_target": uncapped_target,
        "effective_daily_target": effective_daily_target,
        "released_target_now": released_target_now,
        "remaining_daily": remaining_daily,
        "remaining_released_now": remaining_released_now,
        "backpressure_active": backpressure_active,
        "backpressure_reasons": bp_reasons,
        "in_flight_72h": in_flight_72h,
        "in_flight_cap": in_flight_cap,
        "pacing_hour": local_hour,
        "pacing_end_hour": end_hour,
    }


def _decision(
    *,
    policy: dict[str, Any],
    metrics: dict[str, int],
    deficits: dict[str, int],
    inventory: dict[str, int],
    pressure: dict[str, int],
    budget: dict[str, Any],
    capacity: dict[str, Any],
    health: dict[str, Any],
) -> dict[str, Any]:
    research_budget_remaining = int(metrics.get("research_budget_remaining",max(
        0,
        int(policy["daily_research_hard_cap"]) - int(metrics.get("research_budget_consumed", metrics.get("researched", 0)) or 0),
    )))
    research_needed = bool(
        inventory["research_backlog"] > 0
        and research_budget_remaining > 0
        and (deficits["researched"] > 0 or deficits["qualified"] > 0)
    )
    if not policy["enabled"]:
        return {
            "mode": "paused",
            "would_action": "none",
            "next_lane": None,
            "stop_reason": "outside_acquisition_policy",
            "draft_allowed": False,
            "draft_pause_reason": "outside_acquisition_policy",
        }
    # A zero-yield alert must be visible as unhealthy, but must not freeze
    # unrelated candidate/source lanes. Only real infrastructure failures
    # justify a global acquisition pause.
    infrastructure_failures = [
        reason for reason in health.get("reasons", [])
        if reason != "research_zero_value_3_plus_candidates"
    ]
    if infrastructure_failures:
        return {
            "mode": "paused",
            "would_action": "none",
            "next_lane": None,
            "stop_reason": "system_unhealthy",
            "draft_allowed": False,
            "draft_pause_reason": "system_unhealthy",
        }
    # Customer-specific human tasks, uncertain delivery and channel warnings
    # remain visible as business pressure, but must NEVER block unrelated
    # customers from safe research, promotion or human-approval-only drafts.
    # Recipient/company-specific contact, opt-out, bounce and duplicate gates
    # are enforced again by the individual preparation/promotion services.
    # Global draft capacity and genuine system-health gates remain effective.
    draft_pause_reason = None
    if (
        (budget.get("at_cap") or {}).get("total")
        or (budget.get("at_cap") or {}).get("email")
    ):
        draft_pause_reason = "approval_cap_reached"
    elif not capacity["email_first_touch_allowed"]:
        draft_pause_reason = "approval_cap_reached"
    draft_allowed = draft_pause_reason is None

    # Always consume the closest-to-value eligible inventory first.
    executable_first_touch=inventory.get("first_touch_executable_backlog",inventory["first_touch_backlog"])
    if executable_first_touch > 0 and draft_allowed:
        return {
            "mode": "continue",
            "would_action": "prepare_first_touch",
            "next_lane": "first_touch_draft",
            "stop_reason": None,
            "draft_allowed": True,
            "draft_pause_reason": None,
        }
    if not any(deficits.values()) and not inventory["first_touch_backlog"]:
        return {
            "mode": "completed",
            "would_action": "none",
            "next_lane": None,
            "stop_reason": "daily_target_met",
            "draft_allowed": False,
            "draft_pause_reason": "daily_target_met",
        }

    if deficits["promoted"] > 0 and inventory["promotable_backlog"] > 0:
        return {
            "mode": "continue",
            "would_action": "promote",
            "next_lane": "promotion",
            "stop_reason": None,
            "draft_allowed": draft_allowed,
            "draft_pause_reason": draft_pause_reason,
        }
    if research_needed:
        return {
            "mode": "continue",
            "would_action": "research",
            "next_lane": "research",
            "stop_reason": None,
            "draft_allowed": draft_allowed,
            "draft_pause_reason": draft_pause_reason,
        }
    if not policy.get("research_budget_scope") and research_budget_remaining <= 0 and inventory["research_backlog"] > 0 and (
        deficits["researched"] > 0 or deficits["qualified"] > 0
    ):
        return {"mode": "paused", "would_action": "none", "next_lane": None,
                "stop_reason": "research_quality_cap_reached",
                "draft_allowed": draft_allowed, "draft_pause_reason": draft_pause_reason}
    if deficits["discovered"] > 0 and inventory.get(
        "discovery_executable_backlog",inventory["discovery_backlog"]
    ) < int(policy["max_discovery_backlog"]):
        return {
            "mode": "continue",
            "would_action": "discover",
            "next_lane": "discovery",
            "stop_reason": None,
            "draft_allowed": draft_allowed,
            "draft_pause_reason": draft_pause_reason,
        }

    if (
        deficits["qualified"] > 0
        and inventory["research_backlog"] > 0
        and research_budget_remaining <= 0
    ):
        stop_reason = "research_quality_cap_reached"
    elif inventory["first_touch_backlog"] > 0 and (draft_pause_reason or not executable_first_touch):
        stop_reason = draft_pause_reason or "approval_cap_reached"
    elif inventory.get(
        "discovery_executable_backlog",inventory["discovery_backlog"]
    ) >= int(policy["max_discovery_backlog"]):
        stop_reason = "discovery_backlog_full"
    elif inventory["research_backlog"] >= int(policy["max_research_backlog"]):
        stop_reason = "research_backlog_full"
    elif inventory["promotable_backlog"] >= int(policy["max_promotable_backlog"]):
        stop_reason = "promotion_backlog_full"
    else:
        stop_reason = "quality_below_threshold"

    return {
        "mode": "paused",
        "would_action": "none",
        "next_lane": None,
        "stop_reason": stop_reason,
        "draft_allowed": draft_allowed,
        "draft_pause_reason": draft_pause_reason,
    }


def _decode_run(row) -> dict[str, Any] | None:
    if not row:
        return None
    out = dict(row)
    for key in ("policy_json", "snapshot_json"):
        out[key[:-5]] = _json(out.pop(key, "{}"), {})
    return out


def get_run(conn, *, day: str, timezone: str) -> dict[str, Any] | None:
    return _decode_run(
        conn.execute(
            """SELECT * FROM acquisition_daily_runs
               WHERE business_date=? AND timezone=?""",
            (day, timezone),
        ).fetchone()
    )


def list_runs(conn, *, limit: int = 30) -> list[dict[str, Any]]:
    cap = max(1, min(int(limit), 365))
    return [
        _decode_run(row)
        for row in conn.execute(
            """SELECT * FROM acquisition_daily_runs
               ORDER BY business_date DESC, updated_at DESC, id DESC LIMIT ?""",
            (cap,),
        ).fetchall()
    ]


def preview(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
) -> dict[str, Any]:
    # Compute the multi-connection queue snapshot BEFORE starting read queries
    # on `conn` so PostgreSQL does not hold `conn` idle-in-transaction across
    # the prospect scan.
    agent_snapshot = AGENT_WORK.queue_snapshot(limit=500)
    configured_policy = get_policy(conn)
    day = business_date(as_of=as_of, timezone=configured_policy["timezone"])
    existing_run = get_run(conn, day=day, timezone=configured_policy["timezone"])
    # A business-day run freezes its targets/policy when first created. Later
    # settings changes affect tomorrow/new runs, not the semantics of today's run.
    policy = _normalize_policy(
        existing_run.get("policy") if existing_run else configured_policy
    )
    metrics = _funnel_metrics(conn, day, policy)
    triage_stock_backlog = int((agent_snapshot.get("counts") or {}).get("review_triage") or 0)
    RESEARCH_CONTINUITY.record_authoritative_stock_backlog(conn, day, triage_stock_backlog)
    research_continuity = RESEARCH_CONTINUITY.configured_snapshot(
        conn, day, policy["timezone"], policy["daily_research_hard_cap"], metrics["researched"],
        stock_backlog=triage_stock_backlog,
        today_discovered=metrics.get("discovered"),
        as_of=as_of,
        stock_source_override="queue_snapshot_live",
    )
    import account_limit_config as LIMIT
    if LIMIT.enabled(conn):
        # Live administrator quota overrides yesterday's frozen target policy.
        policy={**policy,"daily_research_hard_cap":research_continuity["configured_limit"],
                "research_budget_scope":research_continuity["configured_scope"]}
    provider_monitor=PROVIDER_MONITOR.report(conn,as_of=as_of)
    # Separate productive outcomes from real resource reservations;
    # preserve unexplained historical usage conservatively.
    research_continuity["controller_reserved_candidates"] = int(metrics["researched"])
    research_continuity["reservation_reconciled"] = (
        research_continuity["reserved_candidates"] == int(metrics["researched"])
    )
    # The productive candidate metric includes cache-only verification.
    # Preserve any unexplained legacy productive reservations conservatively,
    # but do not double-charge known cache-only events.
    metrics["research_budget_consumed"]=research_continuity["budget_consumed"]
    metrics["research_budget_remaining"]=research_continuity["remaining_slots"]
    system_activity_metrics = _system_activity_metrics(conn, day, policy)
    inventory = _inventory(
        conn,
        triage_slots=research_continuity["triage_remaining_slots"],
        new_slots=research_continuity["new_remaining_slots"],
        agent_snapshot=agent_snapshot,
    )
    pressure = _business_pressure(conn)
    budget = APPROVAL.snapshot(conn)
    capacity = _acquisition_capacity(policy, budget, metrics)
    deficits = _deficits(policy, metrics)
    promotion_quota_plan = compute_dynamic_promotion_plan(
        conn,
        policy=policy,
        promoted_today=int(metrics.get("promoted") or 0),
        promotable_backlog=int(inventory.get("promotable_backlog") or 0),
        budget=budget,
        as_of=as_of,
    )
    if promotion_quota_plan["enabled"]:
        deficits["promoted"] = int(promotion_quota_plan["remaining_released_now"])
    # A live executable backlog, not a daily numerical goal.
    deficits["first_touch_drafts"] = min(inventory["first_touch_executable_backlog"],capacity["usable_slots"]["email"],capacity["usable_slots"]["total"])
    health = _system_health(runtime)
    yield_health = _research_yield_health(conn, day, int(metrics["researched"]))
    if yield_health["alert"]:
        health = {**health, "evaluable": True, "healthy": False,
                  "reasons": [*health.get("reasons", []), yield_health["reason"]]}
    decision = _decision(
        policy=policy,
        metrics=metrics,
        deficits=deficits,
        inventory=inventory,
        pressure=pressure,
        budget=budget,
        capacity=capacity,
        health=health,
    )
    return {
        "version": VERSION,
        "phase": PHASE,
        "business_date": day,
        "timezone": policy["timezone"],
        "execution_enabled": CONTROLLER_ENABLED,
        "safety": {
            "starts_discovery": CONTROLLER_ENABLED,
            "researches_prospects": CONTROLLER_ENABLED,
            "promotes_candidates": CONTROLLER_ENABLED,
            "creates_outbound_drafts": CONTROLLER_ENABLED,
            "first_touch_email_only": True,
            "whatsapp_first_touch_enabled": False,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
            "writes_business_entities": CONTROLLER_ENABLED,
            "daily_run_metadata_only": not CONTROLLER_ENABLED,
        },
        "policy": policy,
        "configured_policy_changed": bool(
            existing_run and _normalize_policy(configured_policy) != policy
        ),
        "metrics": metrics,
        "research_budget_continuity": research_continuity,
        "promotion_quota_plan": promotion_quota_plan,
        "provider_usage_and_outcomes": provider_monitor,
        "system_activity_metrics": system_activity_metrics,
        "deficits": deficits,
        "inventory": inventory,
        "business_pressure": pressure,
        "approval_budget": budget,
        "acquisition_capacity": capacity,
        "system_health": health,
        "research_yield_health": yield_health,
        "decision": decision,
        "run": existing_run,
    }


def ensure_today_run(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
    actor: str = "web",
) -> dict[str, Any]:
    """Create/refresh today's summary row only; never execute acquisition work."""
    snap = preview(conn, runtime=runtime, as_of=as_of)
    day = snap["business_date"]
    timezone = snap["timezone"]
    existing = conn.execute(
        """SELECT * FROM acquisition_daily_runs
           WHERE business_date=? AND timezone=?""",
        (day, timezone),
    ).fetchone()
    now = now_str()
    policy = snap["policy"]
    metrics = snap["metrics"]
    decision = snap["decision"]
    if decision["mode"] == "completed":
        status = "completed"
        completed_at = now
    elif decision["mode"] == "paused":
        status = "paused"
        completed_at = None
    else:
        status = "running"
        completed_at = None

    values = {
        "status": status,
        "target_discovered": int(policy["daily_discovered_target"]),
        "target_researched": int(policy["daily_researched_target"]),
        "target_qualified": int(policy["daily_qualified_target"]),
        "target_promoted": int(
            (snap.get("promotion_quota_plan") or {}).get("effective_daily_target")
            if (snap.get("promotion_quota_plan") or {}).get("enabled")
            else policy["daily_promoted_target"]
        ),
        "target_first_touch_drafts": 0,  # retired legacy NOT NULL reporting column; not a limit
        "actual_discovered": int(metrics["discovered"]),
        "actual_researched": int(metrics["researched"]),
        "actual_qualified": int(metrics["qualified"]),
        "actual_promoted": int(metrics["promoted"]),
        "actual_first_touch_drafts": int(metrics["first_touch_drafts"]),
        "email_drafts_created": int(metrics["email_drafts_created"]),
        "whatsapp_drafts_created": int(metrics["whatsapp_drafts_created"]),
        "replies_received": int(metrics["replies_received"]),
        "opportunities_created": int(metrics["opportunities_created"]),
        "approval_total_at_end": int((snap["approval_budget"].get("counts") or {}).get("total") or 0),
        "stop_reason": decision.get("stop_reason") or decision.get("draft_pause_reason"),
        "last_action": "read_model_refresh",
        "last_error": None,
        "policy_json": json.dumps(policy, ensure_ascii=False, sort_keys=True),
        "snapshot_json": json.dumps(
            {
                "metrics": metrics,
                "system_activity_metrics": snap["system_activity_metrics"],
                "deficits": snap["deficits"],
                "inventory": snap["inventory"],
                "business_pressure": snap["business_pressure"],
                "approval_budget": snap["approval_budget"],
                "acquisition_capacity": snap["acquisition_capacity"],
                "system_health": snap["system_health"],
                "decision": decision,
                "promotion_quota_plan": snap.get("promotion_quota_plan"),
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        "updated_at": now,
        "completed_at": completed_at,
    }

    if existing:
        assignments = ",".join(f"{key}=?" for key in values)
        conn.execute(
            f"UPDATE acquisition_daily_runs SET {assignments} WHERE id=?",
            (*values.values(), existing["id"]),
        )
        run_id = existing["id"]
        created = False
    else:
        run_id = IdGen(conn, "acquisition_daily_runs", "ACQ").next()
        conn.execute(
            """INSERT INTO acquisition_daily_runs(
                 id,business_date,timezone,status,
                 target_discovered,target_researched,target_qualified,
                 target_promoted,target_first_touch_drafts,
                 actual_discovered,actual_researched,actual_qualified,
                 actual_promoted,actual_first_touch_drafts,
                 email_drafts_created,whatsapp_drafts_created,
                 replies_received,opportunities_created,
                 approval_total_at_start,approval_total_at_end,
                 stop_reason,last_action,last_error,policy_json,snapshot_json,
                 started_at,updated_at,completed_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, day, timezone, status,
                values["target_discovered"], values["target_researched"],
                values["target_qualified"], values["target_promoted"],
                values["target_first_touch_drafts"], values["actual_discovered"],
                values["actual_researched"], values["actual_qualified"],
                values["actual_promoted"], values["actual_first_touch_drafts"],
                values["email_drafts_created"], values["whatsapp_drafts_created"],
                values["replies_received"], values["opportunities_created"],
                int((snap["approval_budget"].get("counts") or {}).get("total") or 0),
                values["approval_total_at_end"], values["stop_reason"],
                values["last_action"], values["last_error"], values["policy_json"],
                values["snapshot_json"], now, now, completed_at,
            ),
        )
        created = True

    run = get_run(conn, day=day, timezone=timezone)
    return {
        "ok": True,
        "created": created,
        "actor": actor,
        "execution_enabled": False,
        "run": run,
        "preview": {**snap, "run": run},
    }
