"""P3: bounded two-hour no-progress detector for acquisition.

Recovery delegates to the existing guarded acquisition controller. This
module never approves, schedules or transmits customer messages.
"""
from __future__ import annotations
import datetime as dt
import json

import daily_acquisition_service as DAS
import notification_service as NS
from db import now_str

VERSION = "acquisition-idle-recovery-p3-v2"
WINDOW = dt.timedelta(hours=2)
COOLDOWN = dt.timedelta(hours=2)
SCOPE = "LANJING"
NOTICE = "acquisition-no-progress-120-minutes"


def inspect(conn, *, current=None, daily=None):
    current = current or dt.datetime.now()
    daily = daily or DAS.preview(conn, as_of=current)
    cutoff = (current - WINDOW).strftime("%Y-%m-%d %H:%M:%S")
    activity_metrics = {
        "new_candidates": conn.execute(
            "SELECT COUNT(*) FROM prospect_candidates WHERE created_at>=?", (cutoff,)
        ).fetchone()[0],
        "research_updates": conn.execute(
            "SELECT COUNT(*) FROM prospect_candidates WHERE last_contact_research_at>=?", (cutoff,)
        ).fetchone()[0],
        "new_drafts": conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE created_at>=?", (cutoff,)
        ).fetchone()[0],
    }
    # Discovery/research activity is not the same as commercial progress. A
    # stream of newly-created or re-triaged candidates must not mask a zero-yield
    # funnel after the research budget is exhausted.
    commercial_progress = {
        "qualified_candidates": conn.execute(
            """SELECT COUNT(DISTINCT id) FROM (
                 SELECT id FROM prospect_candidates WHERE created_at>=? AND created_at<=? AND discovery_status='qualified'
                 UNION SELECT entity_id AS id FROM change_log WHERE entity='prospect_candidates'
                 AND field='discovery_status' AND new_value='qualified' AND COALESCE(old_value,'')<>'qualified'
                 AND changed_at>=? AND changed_at<=?)""",
            (cutoff,current.strftime("%Y-%m-%d %H:%M:%S"),cutoff,current.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()[0],
        "promoted_candidates": conn.execute(
            """SELECT COUNT(DISTINCT entity_id) FROM change_log
               WHERE entity='prospect_candidates' AND field='discovery_status'
               AND new_value='promoted_to_crm' AND COALESCE(old_value,'')<>'promoted_to_crm'
               AND changed_at>=? AND changed_at<=?""",
            (cutoff,current.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()[0],
        "first_touch_drafts": conn.execute(
            """SELECT COUNT(DISTINCT e.id) FROM email_outbox e
               JOIN tasks t ON t.id=e.task_id
               WHERE e.created_at>=? AND e.status<>'cancelled'
                 AND t.task_type='first_touch'""",
            (cutoff,),
        ).fetchone()[0],
        "applied_replies": conn.execute(
            """SELECT COUNT(DISTINCT i.customer_id) FROM email_inbound i JOIN events e ON e.id=i.event_id AND e.customer_id=i.customer_id
               WHERE i.received_at_bj>=? AND i.received_at_bj<=? AND i.kind='reply' AND i.match_status='applied'
               AND i.ai_ignored_at IS NULL AND e.direction IN ('in','inbound')
               AND (e.intent IN ('询价','索样','要资料','技术交流','inquiry','rfq','sample_request')
                    OR e.event_type IN ('询价','索样','要资料','技术交流'))
               AND COALESCE(e.intent,'') NOT IN ('自动回复','休假中','拒绝','无关推销','退信','unsubscribe','auto_reply','out_of_office')""",
            (cutoff,current.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()[0],
        "new_opportunities": conn.execute(
            "SELECT COUNT(*) FROM sales_opportunities WHERE created_at>=?",
            (cutoff,),
        ).fetchone()[0],
    }
    history = conn.execute(
        """SELECT COUNT(*),MIN(started_at) FROM worker_orchestrator_runs
           WHERE status='completed' AND started_at<=?""",
        (current.strftime("%Y-%m-%d %H:%M:%S"),)
    ).fetchone()
    adequate_history = bool(history[0] >= 2 and history[1] and history[1] <= cutoff)
    active = conn.execute(
        "SELECT COUNT(*) FROM discovery_runs WHERE status IN ('pending','running')"
    ).fetchone()[0]
    unmet = any(int(n or 0)>0 for n in (daily.get("deficits") or {}).values())
    decision = daily.get("decision") or {}
    activity_detected = any(int(value or 0) > 0 for value in activity_metrics.values())
    candidate_activity_detected = any(
        int(activity_metrics.get(key) or 0) > 0
        for key in ("new_candidates", "research_updates")
    )
    commercial_progress_detected = any(
        int(value or 0) > 0 for value in commercial_progress.values()
    )
    stalled = unmet and adequate_history and not commercial_progress_detected
    lane = decision.get("next_lane")
    stop_reason = decision.get("stop_reason")
    cap_or_safety_block = stop_reason in {
        "research_quality_cap_reached",
        "system_unhealthy",
        "outside_acquisition_policy",
        "daily_target_met","zero_yield_backoff","discovery_cooldown","discovery_scope_cooldown",
        "provider_retry","research_quality_cap_waiting",
    }
    return {
        "version": VERSION, "stalled": bool(stalled), "window_minutes": 120,
        "metrics": activity_metrics,
        "activity_detected": activity_detected,
        "candidate_activity_detected": candidate_activity_detected,
        "commercial_progress": commercial_progress,
        "commercial_progress_detected": commercial_progress_detected,
        "stalled_reason": (
            "activity_without_commercial_conversion" if activity_detected else "no_activity"
        ) if stalled else None,
        "active_discovery": active,
        "unmet_daily_target": unmet, "adequate_history": adequate_history,
        "lane": lane, "stop_reason": stop_reason,
        "safe_recovery_eligible": bool(
            stalled and not active
            and (
                lane == "research"
                or (lane == "discovery" and not candidate_activity_detected)
            )
            and not cap_or_safety_block
        ),
        "auto_approve": False, "auto_schedule": False, "auto_send": False,
    }


def reconcile(conn, *, daily_result=None, current=None, retry_fn=None, runtime=None):
    current = current or dt.datetime.now()
    # No business inventory changed in a discovery-cooldown cycle. Reuse
    # its current Daily snapshot instead of launching another full preview
    # inside the same serial Orchestrator step.
    cached = (daily_result or {}).get("preview") or {}
    can_reuse = (
        str((daily_result or {}).get("action") or "")
        in {"discovery_cooldown", "discovery_scope_cooldown","research_quality_cap_reached","discovery_backlog_full","daily_target_met","quality_below_threshold"}
        and isinstance(cached, dict)
        and bool(cached.get("inventory"))
        and str(cached.get("business_date") or "")
        == DAS.business_date(as_of=current, timezone=str(cached.get("timezone") or "Asia/Shanghai"))
    )
    daily = cached if can_reuse else DAS.preview(conn, as_of=current, runtime=runtime)
    out = inspect(conn, current=current, daily=daily)
    last = conn.execute(
        "SELECT last_attempt_at FROM acquisition_idle_recovery WHERE scope=?",
        (SCOPE,),
    ).fetchone()
    try:
        previously = dt.datetime.fromisoformat(str(last[0])[:19]) if last else None
    except ValueError:
        previously = None
    cooled = previously is None or current - previously >= COOLDOWN
    already_started = daily_result is not None
    reason = "healthy"
    result = None
    if out["stalled"]:
        reason = (
            "cooldown" if not cooled else
            "current_cycle_active" if already_started else
            "active_discovery_in_flight" if out["active_discovery"] else
            "guarded_recovery" if out["safe_recovery_eligible"] else
            str(out["stop_reason"] or "no_safe_research_lane")
        )
        if cooled:
            NS.upsert_notification(
                conn, dedupe_key=NOTICE, kind="acquisition_supply",
                severity="warning",
                title="CRM 自动获客两小时缺少商业转化",
                body=(
                    f"最近 120 分钟活动={'有' if out['activity_detected'] else '无'}；"
                    f"商业进展={json.dumps(out['commercial_progress'],ensure_ascii=False)}；"
                    f"诊断：{reason}。新增候选不等同于合格潜客。"
                    "保持原审批、证据、配额和发送安全门槛。"
                ),
            )
            # Commit the two-hour cooldown before any optional provider call.
            conn.execute(
                """INSERT INTO acquisition_idle_recovery
                     (scope,last_attempt_at,last_action,last_reason,updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(scope) DO UPDATE SET
                     last_attempt_at=excluded.last_attempt_at,
                     last_action=excluded.last_action,
                     last_reason=excluded.last_reason,updated_at=excluded.updated_at""",
                (SCOPE,current.strftime("%Y-%m-%d %H:%M:%S"),
                 "diagnose",reason,now_str()),
            )
            conn.commit()
            if reason == "guarded_recovery":
                try:
                    if retry_fn is None:
                        import daily_acquisition_controller as DAC
                        retry_fn = lambda: DAC.run_once(limit=2)
                    result = retry_fn()
                except Exception as error:
                    result = {"ok": False, "error": str(error)[:230]}
                reason = str((result or {}).get("action") or "guarded_recovery_attempted")
            conn.execute(
                """UPDATE acquisition_idle_recovery
                   SET last_action=?,last_reason=?,last_result_json=?,updated_at=?
                   WHERE scope=?""",
                ("guarded_recovery" if result is not None else "diagnose",
                 reason,json.dumps(result or {},ensure_ascii=False,default=str)[:5000],
                 now_str(),SCOPE),
            )
    else:
        NS.resolve_notification(conn,NOTICE)
    out.update({"action":reason,"recovery_result":result,
                "cooldown":not cooled,"external_sent":False})
    if runtime is not None:
        import acquisition_health_v3 as HEALTH
        conn.execute("SAVEPOINT acquisition_health_v3")
        try:
            out["v3_health"]=HEALTH.reconcile(conn,daily=daily,runtime=runtime,current=current)
            conn.execute("RELEASE SAVEPOINT acquisition_health_v3")
        except Exception as exc:
            conn.execute("ROLLBACK TO SAVEPOINT acquisition_health_v3")
            conn.execute("RELEASE SAVEPOINT acquisition_health_v3")
            out["v3_health"]={"version":HEALTH.VERSION,"status":"unavailable","error":type(exc).__name__}
    return out
