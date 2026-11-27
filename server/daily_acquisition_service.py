"""Daily Acquisition policy/read model and Daily Run state.

DA-01/02 established the read model. DA-03/04 added bounded Discovery,
research-only and Guard-clean Promotion. DA-05 may additionally prepare a limited
Email first-touch draft, but approval/scheduling/sending remain strictly manual.
"""
from __future__ import annotations

import datetime
import json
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
        "max_discovery_backlog",
        "max_research_backlog", "max_promotable_backlog",
        "reserve_whatsapp_approval_slots",
        "max_new_first_touch_whatsapp_drafts_per_day",
    }
    bool_keys = {
        "enabled", "prefer_email_first_touch", "allow_auto_whatsapp_draft",
        "allow_auto_linkedin",
    }
    for key in int_keys:
        try:
            out[key] = max(0, int(out[key]))
        except (TypeError, ValueError):
            out[key] = int(DEFAULT_POLICY[key])
    for key in bool_keys:
        out[key] = bool(out[key])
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


def get_policy(conn) -> dict[str, Any]:
    """Read the optional acquisition policy; absent/partial rows use safe defaults."""
    row = conn.execute(
        "SELECT value_json FROM discovery_settings WHERE setting_key=?",
        (SETTING_KEY,),
    ).fetchone()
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


def _system_activity_metrics(conn, day: str, policy: dict[str, Any]) -> dict[str, int]:
    start, end = _day_bounds(day)
    qualified_threshold = int(
        DISCOVERY_SETTINGS.get_core(conn).get("qualified_threshold") or 60
    )

    discovered = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE created_at>=? AND created_at<?""",
        (start, end),
    )
    researched = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE IFNULL(last_contact_research_at,'')>=?
             AND last_contact_research_at<?
             AND COALESCE(contact_research_status,'not_started')<>'not_started'""",
        (start, end),
    )
    qualified = _count(
        conn,
        """SELECT COUNT(*) FROM prospect_candidates
           WHERE IFNULL(updated_at,'')>=? AND updated_at<?
             AND discovery_status IN ('qualified','promoted_to_crm')
             AND COALESCE(total_score,0)>=?""",
        (start, end, qualified_threshold),
    )
    promoted = _count(
        conn,
        """SELECT COUNT(*) FROM customers
           WHERE source_primary='Prospect Discovery'
             AND created_at>=? AND created_at<?""",
        (start, end),
    )

    email_drafts = _count(
        conn,
        """SELECT COUNT(*)
           FROM email_outbox o
           JOIN customers c ON c.id=o.customer_id
           LEFT JOIN tasks t ON t.id=o.task_id
           WHERE o.created_at>=? AND o.created_at<?
             AND c.source_primary='Prospect Discovery'
             AND COALESCE(t.task_type,t.inferred_task_type)='first_touch'""",
        (start, end),
    )
    whatsapp_drafts = _count(
        conn,
        """SELECT COUNT(*)
           FROM whatsapp_outbox o
           JOIN customers c ON c.id=o.customer_id
           LEFT JOIN tasks t ON t.id=o.task_id
           WHERE o.created_at>=? AND o.created_at<?
             AND c.source_primary='Prospect Discovery'
             AND COALESCE(t.task_type,t.inferred_task_type)='first_touch'""",
        (start, end),
    )
    replies = _count(
        conn,
        """SELECT COUNT(*)
           FROM events e JOIN customers c ON c.id=e.customer_id
           WHERE e.direction IN ('in','inbound')
             AND e.occurred_at_bj>=? AND e.occurred_at_bj<?
             AND c.source_primary='Prospect Discovery'""",
        (start, end),
    )
    opportunities = _count(
        conn,
        """SELECT COUNT(*) FROM sales_opportunities
           WHERE source_candidate_id IS NOT NULL
             AND created_at>=? AND created_at<?""",
        (start, end),
    )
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


def _funnel_metrics(conn, day: str, policy: dict[str, Any]) -> dict[str, int]:
    """Daily Acquisition-owned funnel only.

    Manual/API Discovery and unrelated Agent Work remain visible in
    system_activity_metrics but must never be presented as automatic
    acquisition output.
    """
    start, end = _day_bounds(day)
    qualified_threshold = int(
        DISCOVERY_SETTINGS.get_core(conn).get("qualified_threshold") or 60
    )
    discovered = _count(
        conn,
        """SELECT COUNT(*)
             FROM prospect_candidates pc
             JOIN discovery_runs dr ON dr.id=pc.discovery_run_id
            WHERE dr.created_by='daily_acquisition'
              AND pc.created_at>=? AND pc.created_at<?""",
        (start, end),
    )
    researched = _count(
        conn,
        """SELECT COUNT(DISTINCT json_extract(j.value,'$.item.source_ref'))
             FROM agent_work_runs aw, json_each(aw.result_json,'$.results') j
            WHERE aw.actor='daily_acquisition'
              AND aw.started_at>=? AND aw.started_at<?
              AND json_extract(j.value,'$.status')='researched'
              AND (
                COALESCE(json_array_length(j.value,'$.research.accepted_contact_ids'),0)>0
                OR json_extract(j.value,'$.research.state_after')
                   IN ('recommended','gateway','category_review')
                OR json_extract(j.value,'$.triage.state_after')
                   IN ('recommended','gateway','category_review')
              )
              AND COALESCE(json_extract(j.value,'$.item.source_ref'),'')<>''""",
        (start, end),
    )
    qualified = _count(
        conn,
        """WITH agent_candidates(candidate_id) AS (
             SELECT pc.id
               FROM prospect_candidates pc
               JOIN discovery_runs dr ON dr.id=pc.discovery_run_id
              WHERE dr.created_by='daily_acquisition'
                AND pc.created_at>=? AND pc.created_at<?
             UNION
             SELECT DISTINCT json_extract(j.value,'$.item.source_ref')
               FROM agent_work_runs aw, json_each(aw.result_json,'$.results') j
              WHERE aw.actor='daily_acquisition'
                AND aw.started_at>=? AND aw.started_at<?
                AND COALESCE(json_extract(j.value,'$.status'),'')<>'error'
                AND COALESCE(json_extract(j.value,'$.item.source_ref'),'')<>''
           )
           SELECT COUNT(*)
             FROM prospect_candidates pc
             JOIN agent_candidates a ON a.candidate_id=pc.id
            WHERE pc.updated_at>=? AND pc.updated_at<?
              AND pc.discovery_status IN ('qualified','promoted_to_crm')
              AND COALESCE(pc.total_score,0)>=?""",
        (start, end, start, end, start, end, qualified_threshold),
    )
    promoted = _count(
        conn,
        """SELECT COUNT(DISTINCT entity_id)
             FROM change_log
            WHERE entity='prospect_candidates'
              AND field='discovery_status'
              AND new_value='promoted_to_crm'
              AND actor='daily_acquisition'
              AND changed_at>=? AND changed_at<?""",
        (start, end),
    )
    email_drafts = _count(
        conn,
        """SELECT COUNT(DISTINCT entity_id)
             FROM change_log
            WHERE entity='email_outbox'
              AND field='created'
              AND actor='daily_acquisition'
              AND changed_at>=? AND changed_at<?""",
        (start, end),
    )
    whatsapp_drafts = _count(
        conn,
        """SELECT COUNT(DISTINCT entity_id)
             FROM change_log
            WHERE entity='whatsapp_outbox'
              AND field='created'
              AND actor='daily_acquisition'
              AND changed_at>=? AND changed_at<?""",
        (start, end),
    )
    activity = _system_activity_metrics(conn, day, policy)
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


def _inventory(conn, *, triage_slots: int | None = None) -> dict[str, int]:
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
    agent_snapshot = AGENT_WORK.queue_snapshot(limit=500)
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
    research_backlog = research_contacts + research_deep + triage_executable + cached_verification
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
    if agent_snapshot.get("inventory_v3_full_coverage"):
        active_ids={str(r["id"]) for r in conn.execute("SELECT id FROM prospect_candidates WHERE crm_customer_id IS NULL AND discovery_status IN ('discovered','qualified')")}
        regular=active_ids & set(agent_snapshot.get("inventory_v3_active_executable_ids") or [])
        triage=active_ids & set(agent_snapshot.get("inventory_v3_triage_ids") or [])
        discovery_executable=len(regular)+min(len(triage),triage_executable)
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
            discovery_backlog,
            visible_executable + max(0, discovery_backlog - 500),
        )
    else:
        active_ids = {
            str(row["id"]) for row in conn.execute(
                """SELECT id FROM prospect_candidates
                    WHERE crm_customer_id IS NULL
                      AND discovery_status IN ('discovered','qualified')"""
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
               OR (IFNULL(task_type,'')='' AND IFNULL(note,'') LIKE '【客户新回复待处理】%')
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
             AND IFNULL(t.due_date,'')<>'' AND t.due_date<=?
             AND NOT EXISTS (
               SELECT 1 FROM email_outbox e
                WHERE e.task_id=t.id
                  AND e.status IN ('awaiting_approval','approved','scheduled','sending')
                  AND IFNULL(e.needs_attention,0)=0
             )
             AND NOT EXISTS (
               SELECT 1 FROM whatsapp_outbox w
                WHERE w.task_id=t.id
                  AND w.status IN ('awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
                  AND IFNULL(w.needs_attention,0)=0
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
    start, end = _day_bounds(day)
    attempted = _count(conn, """SELECT COUNT(DISTINCT json_extract(j.value,'$.item.source_ref'))
        FROM agent_work_runs aw, json_each(aw.result_json,'$.results') j
        WHERE aw.actor='daily_acquisition' AND aw.started_at>=? AND aw.started_at<?
          AND COALESCE(json_extract(j.value,'$.item.source_ref'),'')<>''""", (start, end))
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
    configured_policy = get_policy(conn)
    day = business_date(as_of=as_of, timezone=configured_policy["timezone"])
    existing_run = get_run(conn, day=day, timezone=configured_policy["timezone"])
    # A business-day run freezes its targets/policy when first created. Later
    # settings changes affect tomorrow/new runs, not the semantics of today's run.
    policy = _normalize_policy(
        existing_run.get("policy") if existing_run else configured_policy
    )
    metrics = _funnel_metrics(conn, day, policy)
    research_continuity = RESEARCH_CONTINUITY.configured_snapshot(
        conn, day, policy["timezone"], policy["daily_research_hard_cap"],metrics["researched"]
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
        conn, triage_slots=research_continuity["triage_remaining_slots"]
    )
    pressure = _business_pressure(conn)
    budget = APPROVAL.snapshot(conn)
    capacity = _acquisition_capacity(policy, budget, metrics)
    deficits = _deficits(policy, metrics)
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
        "target_promoted": int(policy["daily_promoted_target"]),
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
