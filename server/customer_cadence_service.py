"""Deterministic customer follow-up cadence coverage.

Purpose:
- keep every actively contacted customer on one clear next-step timeline;
- materialize the unified D7 / D15 / D30 follow-ups and D90 quiet review;
- never approve, schedule, or send external messages;
- skip customers with replies, active outboxes, open Tasks, stops, or exclusions.

This module is deliberately evidence-first.  It only creates an internal Task from
reliable outbound history already stored in CRM.  When a follow-up Task becomes
due, the General Task Worker still performs its normal reply/bounce/safety checks
and any customer-facing draft remains approval-gated.
"""
from __future__ import annotations

import datetime
import re
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from db import IdGen, now_str
from importers import common as C
import services as SV
import customer_followup_policy_v2_overlay as POLICY_V2_OVERLAY
import cadence_policy_v3 as CV3

VERSION = "customer-cadence-v2"
CONTACTED_STATUSES = set(SV.CADENCE_STATUSES)
HARD_STOP_STATUSES = {"暂停", "不再开发", "无效联系人"}

# Unified SOP: first touch -> D7 -> D15 -> D30 final follow-up -> D90 quiet review.
# Stage offsets are calendar days after actual send, snapped to the customer's next
# workday at 09:00 local.  A minimum gap from the latest outbound prevents catch-up
# repair from stacking multiple touches too close together.
STAGES = (
    {
        "index": 1,
        "label": "第7天",
        "offset_days": 7,
        "min_gap_days": 7,
        "task_type": "no_reply_followup",
        "kind": "follow_up",
        "is_send": 1,
        "priority": "A",
        "action": "第7天跟进：确认是否属于其采购/技术评估范围；不重复完整产品列表",
        "auto_policy": "prepare_followup",
    },
    {
        "index": 2,
        "label": "第15天",
        "offset_days": 15,
        "min_gap_days": 8,
        "task_type": "no_reply_followup",
        "kind": "follow_up",
        "is_send": 1,
        "priority": "A",
        "action": "第15天复核：比较此前已发送内容与客户回复，优先有意义的应用/产品切入点；普通首次提醒可简短跟进，多次转介未回复则先研究",
        "auto_policy": "prepare_followup",
    },
    {
        "index": 3,
        "label": "第30天最后跟进",
        "offset_days": 30,
        "min_gap_days": 15,
        "task_type": "no_reply_followup",
        "kind": "follow_up",
        "is_send": 1,
        "priority": "B",
        "action": "第30天商务复核：检查真实回复、历史转介请求与采购联系人；有合理价值才生成审核稿，否则自动研究/等待，不为填满节奏重复催促",
        "auto_policy": "prepare_followup",
    },
    {
        "index": 4,
        "label": "第90天低频复核",
        "offset_days": 90,
        "min_gap_days": 60,
        "task_type": "low_frequency_review",
        "kind": "waiting",
        "is_send": 0,
        "priority": "C",
        "action": "第90天低频复核：复核真实回复/项目/联系人变化；无新增价值则转低频维护，不再高频外发",
        "auto_policy": "low_frequency",
    },
)


def _dt(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except (TypeError, ValueError):
        return None


def _now(value: datetime.datetime | None = None) -> datetime.datetime:
    return value or _dt(now_str()) or datetime.datetime.now()


def _reliable_reply_after(conn, customer_id: str, anchor: str | None) -> bool:
    if not anchor:
        return False
    row = conn.execute(
        """SELECT 1 FROM events
           WHERE customer_id=?
             AND direction IN ('in','inbound')
             AND event_type IN ('客户回复','reply','inbound_reply','email_reply','whatsapp_reply')
             AND COALESCE(occurred_at_bj,'')>?
           LIMIT 1""",
        (customer_id, anchor),
    ).fetchone()
    return row is not None


def _has_active_opportunity(conn, customer_id: str) -> bool:
    row = conn.execute(
        """SELECT 1 FROM sales_opportunities
           WHERE customer_id=? AND stage NOT IN ('won','lost')
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return row is not None


def _is_quiet_close_task(task: dict[str, Any]) -> bool:
    """Only identify silence-driven closeout Tasks, never generic low-frequency work."""
    if str(task.get("status") or "") != "open":
        return False
    if str(task.get("kind") or "") != "waiting" or int(task.get("is_send") or 0):
        return False
    action = str(task.get("action") or "")
    note = str(task.get("note") or "")
    cadence_d30 = (
        str(task.get("task_type") or "") == "low_frequency_review"
        and f"【系统节奏任务 {VERSION}】第30天 节点。" in note
    )
    explicit_quiet_close = any(token in action for token in (
        "安静收尾", "低频收尾", "第30天收尾", "第30天安静",
    ))
    return cadence_d30 or explicit_quiet_close


def close_quiet_close_tasks(
    conn,
    customer_id: str,
    *,
    trigger_type: str,
    trigger_id: str,
    trigger_at: str | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """Close silence-only closeout Tasks once reply/opportunity evidence invalidates them."""
    if trigger_type not in {"reply", "opportunity"}:
        raise ValueError("trigger_type must be reply or opportunity")
    rows = conn.execute(
        """SELECT * FROM tasks
           WHERE customer_id=? AND status='open' AND kind='waiting' AND COALESCE(is_send,0)=0
           ORDER BY id""",
        (customer_id,),
    ).fetchall()
    closed: list[str] = []
    now = now_str()
    for raw in rows:
        task = dict(raw)
        if not _is_quiet_close_task(task):
            continue
        cur = conn.execute(
            """UPDATE tasks
               SET status='done',done_at=?,processing_state='done',worker_state='done',updated_at=?
               WHERE id=? AND status='open'""",
            (now, now, task["id"]),
        )
        if cur.rowcount != 1:
            continue
        if trigger_type == "reply":
            reason = (
                f"客户已出现有效回复 {trigger_id}"
                + (f"（{trigger_at}）" if trigger_at else "")
                + "，持续沉默前提失效，自动终结安静收尾待办"
            )
        else:
            reason = (
                f"客户已形成活跃潜在商机 {trigger_id}，持续沉默/无商机前提失效，"
                "自动终结安静收尾待办"
            )
        SV.log_change(
            conn, "tasks", task["id"], "status", "open", "done",
            reason=reason, actor=actor,
        )
        closed.append(task["id"])
    return {"closed": closed, "trigger_type": trigger_type, "trigger_id": trigger_id}


def _outbound_history(conn, customer_id: str) -> dict[str, Any] | None:
    """Return unique reliable customer-facing sends in chronological order.

    Durable Email/WhatsApp transport rows are authoritative.  Legacy timeline events
    only fill historical gaps.  This matters because an old reply/follow-up Task can
    accidentally reuse its source event id when a later transport succeeds; reading
    events alone would then miss the new send and immediately create an overdue
    cadence node.
    """
    points: list[dict[str, Any]] = []
    linked_event_ids: set[str] = set()
    seen_message_ids: set[str] = set()
    seen_channel_times: set[tuple[str, str]] = set()

    def add_point(*, ref_id: str, channel: str, at: str, event_id: str | None = None,
                  message_id: str | None = None) -> None:
        channel = str(channel or "").strip().lower()
        at = str(at or "").strip()
        if not channel or not at:
            return
        msg = str(message_id or "").strip().lower()
        if msg and msg in seen_message_ids:
            return
        key = (channel, at)
        if key in seen_channel_times:
            return
        if msg:
            seen_message_ids.add(msg)
        seen_channel_times.add(key)
        points.append({
            "id": ref_id,
            "channel": channel,
            "at": at,
            "event_id": event_id,
            "message_id": message_id,
        })

    # Transport-confirmed sends come first and therefore win de-duplication.
    for r in conn.execute(
        """SELECT id,sent_at,smtp_message_id,crm_event_id FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND COALESCE(sent_at,'')<>''
           ORDER BY sent_at,id""",
        (customer_id,),
    ).fetchall():
        event_id = str(r["crm_event_id"] or "").strip() or None
        if event_id:
            linked_event_ids.add(event_id)
        add_point(
            ref_id=str(r["id"]), channel="email", at=str(r["sent_at"]),
            event_id=None, message_id=r["smtp_message_id"],
        )
    for r in conn.execute(
        """SELECT id,COALESCE(executed_at,updated_at) at,sent_event_id FROM whatsapp_outbox
           WHERE customer_id=? AND status='sent'
             AND COALESCE(COALESCE(executed_at,updated_at),'')<>''
           ORDER BY at,id""",
        (customer_id,),
    ).fetchall():
        event_id = str(r["sent_event_id"] or "").strip() or None
        if event_id:
            linked_event_ids.add(event_id)
        add_point(
            ref_id=str(r["id"]), channel="whatsapp", at=str(r["at"]),
            event_id=None,
        )

    # Legacy events remain useful when pre-MCP/pre-Bridge sends have no outbox row.
    # Administrative/preparation rows (channel=other) are never communication proof.
    events = conn.execute(
        """SELECT id,channel,occurred_at_bj,event_type,summary,body,outcome,source,message_id
           FROM events
           WHERE customer_id=? AND direction IN ('out','outbound')
             AND channel IN ('email','whatsapp')
             AND COALESCE(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj,id""",
        (customer_id,),
    ).fetchall()
    for raw in events:
        r = dict(raw)
        if str(r["id"]) in linked_event_ids:
            continue
        text = " ".join(
            str(r.get(k) or "") for k in ("event_type", "summary", "body", "outcome")
        ).lower()
        ambiguous = any(x in text for x in (
            "尚未发出", "定时发送已排定", "定时发送已设置", "待邮件系统执行",
            "待执行", "准备发送", "待发送确认", "待发送",
        ))
        source = str(r.get("source") or "").lower()
        strong = bool(
            r.get("message_id")
            or "email mcp" in source
            or ("whatsapp" in source and "自动回写" in source)
        )
        # A clean email/WA event without scheduling/preparation language remains a
        # valid legacy manually-confirmed send even if it predates Message-ID storage.
        if ambiguous and not strong:
            continue
        add_point(
            ref_id=str(r["id"]), channel=str(r["channel"]),
            at=str(r["occurred_at_bj"]), event_id=str(r["id"]),
            message_id=r.get("message_id"),
        )

    if not points:
        return None
    points.sort(key=lambda x: (x["at"], x["id"]))
    last = points[-1]
    return {
        "count": len(points),
        "first_at": points[0]["at"],
        "last_at": last["at"],
        "last_channel": last.get("channel"),
        "last_event_id": last.get("event_id"),
        "channels": sorted({p["channel"] for p in points if p.get("channel")}),
        "points": [dict(p) for p in points],
    }


def _has_active_outbox(conn, customer_id: str) -> bool:
    email = conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=?
           AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if email:
        return True
    wa = conn.execute(
        """SELECT 1 FROM whatsapp_outbox WHERE customer_id=?
           AND status IN ('draft','awaiting_approval','approved','scheduled','sending','awaiting_confirmation')
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return wa is not None


def _has_open_task(conn, customer_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
        (customer_id,),
    ).fetchone() is not None


def _local_date(customer: dict, at_bj: str | datetime.datetime) -> datetime.date:
    value = (_dt(at_bj) if isinstance(at_bj, str) else at_bj) or _now()
    zone_name = SV.tz_for(customer.get("country"), customer.get("tz"))
    if ZoneInfo and zone_name:
        try:
            return value.replace(tzinfo=ZoneInfo(SV.CN)).astimezone(
                ZoneInfo(zone_name)).date()
        except Exception:
            pass
    return value.date()


def _elapsed_workdays(customer: dict, first_at: str, current: datetime.datetime) -> int:
    first_date = _local_date(customer, first_at)
    final_date = _local_date(customer, current)
    n = 0
    day = first_date
    while day < final_date:
        day += datetime.timedelta(days=1)
        if SV._local_ok(day, customer.get("country")):
            n += 1
    return n


def _offsets(policy: dict[str, Any] | None) -> tuple[int, ...]:
    return tuple((policy or {}).get("offsets") or CV3.LEGACY_OFFSETS)


def _phase_index(first_at: str, now: datetime.datetime, customer: dict | None = None,
                 policy: dict[str, Any] | None = None) -> int:
    o = _offsets(policy)
    age = (_local_date(customer or {}, now) - _local_date(customer or {}, first_at)).days
    if age < o[0]:
        return 1
    if age < o[1]:
        return 2
    if age < o[2]:
        return 3
    return 4


def _bj_workday_target(customer: dict, anchor_bj: str, days: int) -> datetime.datetime:
    anchor = _dt(anchor_bj) or _now()
    zone_name = SV.tz_for(customer.get("country"), customer.get("tz"))
    target_date = _local_date(customer, anchor) + datetime.timedelta(days=days)
    while not SV._local_ok(target_date, customer.get('country')):
        target_date += datetime.timedelta(days=1)
    if ZoneInfo and zone_name:
        try:
            bj_zone = ZoneInfo(SV.CN)
            local_target = datetime.datetime.combine(
                target_date, datetime.time(9, 0), ZoneInfo(zone_name))
            return local_target.astimezone(bj_zone).replace(tzinfo=None)
        except Exception:
            pass
    return datetime.datetime.combine(target_date, datetime.time(15, 0))



def _consumed_followup_stage(history: dict[str, Any], customer: dict | None = None,
                             policy: dict[str, Any] | None = None) -> int:
    """Return the latest cadence window already consumed by a real follow-up send.

    Historical/legacy tasks can be sent late.  Counting messages alone would treat a
    follow-up sent on day 8 as merely the first D3-5 follow-up and immediately recreate
    the D7-10 step.  Classifying each real follow-up by when it actually happened lets
    a late send consume the window it occurred in while still preserving count-based
    advancement for unusually frequent historical sends.
    """
    first = _dt(history.get("first_at"))
    points = list(history.get("points") or [])
    if not first or len(points) < 2:
        return 0
    consumed = 0
    o = _offsets(policy)
    for point in points[1:]:
        sent = _dt(point.get("at"))
        if not sent:
            continue
        age = (_local_date(customer or {}, sent) - _local_date(customer or {}, history['first_at'])).days
        # A day-8 send consumed the D7 stage, not the upcoming D15 stage.
        # Map actual cadence windows (legacy D7/D15/D30 or the stamped v3
        # policy) to their consumed indices.
        if age < o[1]:
            stage = 1
        elif age < o[2]:
            stage = 2
        elif age < o[3]:
            stage = 3
        else:
            stage = 4
        consumed = max(consumed, stage)
    return consumed


def stage_with_policy(index: int, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Static stage semantics with tier/market offsets from the cadence policy."""
    stage = dict(STAGES[int(index) - 1])
    if not policy or not policy.get("stamped"):
        return stage
    offset = int(policy["offsets"][index - 1])
    stage["offset_days"] = offset
    stage["min_gap_days"] = int(policy["gaps"][index - 1])
    legacy_label = stage["label"]
    legacy_prefix = re.match(r"第\d+天", legacy_label).group(0)
    stage["label"] = legacy_label.replace(legacy_prefix, f"第{offset}天", 1)
    stage["action"] = stage["action"].replace(legacy_prefix, f"第{offset}天", 1)
    stage["policy"] = {k: policy.get(k) for k in ("version", "tier", "tier_source", "market",
                                                   "offsets", "gaps")}
    return stage


def _stage_for(history: dict[str, Any], now: datetime.datetime, customer: dict | None = None,
               policy: dict[str, Any] | None = None) -> dict[str, Any]:
    # Outbound #1 is the first touch. Later sends advance by both count and the
    # cadence window in which they actually occurred. We also skip directly to the
    # current time phase after a long gap rather than replaying missed stages.
    completed_followups = max(0, int(history.get("count") or 0) - 1)
    phase = _phase_index(str(history.get("first_at") or ""), now, customer, policy)
    consumed_stage = _consumed_followup_stage(history, customer, policy)
    stage_index = min(4, max(phase, completed_followups + 1, consumed_stage + 1))
    return stage_with_policy(stage_index, policy)


def _due_for(customer: dict, history: dict[str, Any], stage: dict[str, Any]) -> str:
    from_first = _bj_workday_target(customer, history["first_at"], int(stage["offset_days"]))
    from_last = _bj_workday_target(customer, history["last_at"], int(stage["min_gap_days"]))
    due = max(from_first, from_last)
    return due.strftime("%Y-%m-%d %H:%M")


def _task_policy(stage: dict[str, Any], *, channel: str = "email") -> dict[str, Any]:
    if stage["task_type"] == "low_frequency_review":
        return {
            "on_reply": "analyze_reply",
            "on_no_reply": "low_frequency",
            "after_max_attempts": "low_frequency",
            "channel": "any",
            "allow_channel_switch": False,
            "requires_approval": False,
        }
    channel = channel if channel in {"email", "whatsapp"} else "email"
    return {
        "on_reply": "analyze_reply",
        "on_no_reply": "prepare_followup",
        "on_bounce": "disable_bounced_contact",
        "after_max_attempts": "low_frequency",
        "channel": channel,
        "allow_channel_switch": False,
        "requires_approval": True,
    }


def repair_sent_legacy_statuses(conn, *, actor: str = "cadence_worker") -> list[dict[str, Any]]:
    repaired: list[dict[str, Any]] = []
    rows = conn.execute(
        """SELECT * FROM customers
           WHERE status='待审批' AND excluded=0 AND COALESCE(merged_into,'')=''"""
    ).fetchall()
    for raw in rows:
        customer = dict(raw)
        if _has_active_outbox(conn, customer["id"]):
            continue
        history = _outbound_history(conn, customer["id"])
        if not history:
            continue
        if _reliable_reply_after(conn, customer["id"], history.get("last_at")):
            target = "已回复"
        else:
            channels = set(history.get("channels") or [])
            has_email = any("email" in x for x in channels)
            has_wa = any("whatsapp" in x or x == "wa" for x in channels)
            target = "已双渠道发送" if has_email and has_wa else ("已发WhatsApp" if has_wa else "已发邮件")
        if target == customer.get("status"):
            continue
        conn.execute(
            "UPDATE customers SET status=?,updated_at=? WHERE id=?",
            (target, now_str(), customer["id"]),
        )
        SV.log_change(
            conn, "customers", customer["id"], "status", customer.get("status"), target,
            reason=f"{VERSION}: 权威发送证据存在，修复遗留待审批状态", actor=actor,
        )
        repaired.append({"customer_id": customer["id"], "old": customer.get("status"), "new": target})
    return repaired


def _commercial_research_hold(conn, customer_id: str) -> dict | None:
    """Do not re-materialize the same no-reply send after research-first."""
    rows=conn.execute(
        """SELECT id,note FROM tasks WHERE customer_id=?
           AND note LIKE '%【跟进商务质量复核】%'
           ORDER BY id DESC LIMIT 8""",(customer_id,)).fetchall()
    latest=conn.execute(
        """SELECT id FROM email_outbox WHERE customer_id=? AND status='sent'
           AND sent_at IS NOT NULL ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (customer_id,)).fetchone()
    if not latest:return None
    for row in rows:
        match=re.search(r"\banchor=(EML-[A-Za-z0-9_-]+)\b",str(row["note"] or ""))
        if not match or match.group(1)!=latest["id"]:
            continue
        transition=conn.execute(
            """SELECT changed_at FROM change_log WHERE entity='tasks' AND entity_id=?
               AND actor='followup_commercial_quality'
               ORDER BY id ASC LIMIT 1""",(row["id"],)).fetchone()
        since=transition["changed_at"] if transition else "9999-01-01 00:00:00"
        verified=conn.execute(
            """SELECT id FROM contacts WHERE customer_id=?
               AND COALESCE(verified_at,'')>?
               AND COALESCE(is_do_not_send,0)=0
               AND COALESCE(email,'')<>''
               AND (LOWER(COALESCE(role,'')) LIKE '%purchas%'
                 OR LOWER(COALESCE(role,'')) LIKE '%procur%'
                 OR COALESCE(role_class,'') IN ('采购','采购负责人','purchasing','procurement'))
               LIMIT 1""",(customer_id,since)).fetchone()
        if verified:return None
        return {"task_id":row["id"],"last_sent_id":latest["id"],
                "reason":"commercial_research_first_same_outbound_no_verified_new_buyer"}
    return None


def plan_customer(conn, customer_id: str, *, as_of: datetime.datetime | None = None,
                  min_stage_index: int = 1) -> dict[str, Any]:
    raw = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not raw:
        return {"eligible": False, "reason": "customer_not_found"}
    customer = dict(raw)
    if customer.get("merged_into") or customer.get("excluded"):
        return {"eligible": False, "reason": "merged_or_excluded"}
    if str(customer.get("status") or "") in HARD_STOP_STATUSES:
        return {"eligible": False, "reason": "hard_stop"}
    if str(customer.get("status") or "") not in CONTACTED_STATUSES:
        return {"eligible": False, "reason": "not_contacted_status"}
    import lanjing_manual_info_followup as INFO_HANDOFF
    last_email=conn.execute(
        """SELECT to_addr FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND COALESCE(sent_at,'')<>''
           ORDER BY sent_at DESC,id DESC LIMIT 1""",
        (customer_id,)).fetchone()
    if last_email and INFO_HANDOFF.paused_recipient(
            conn,customer_id,last_email["to_addr"]):
        return {"eligible":False,"reason":"manual_generic_contact_research_pause"}
    import cadence_policy_owner_service as CADENCE_OWNER
    owner = CADENCE_OWNER.decision(conn, customer_id)
    if owner.get("owner") != "generic":
        if owner.get("reason") == "active_commercial_opportunity":
            return {"eligible": False, "reason": "active_opportunity_exists",
                    "cadence_policy_owner": owner}
        if owner.get("reason") in {"customer_replied_after_last_send", "verified_inbound_reply"}:
            return {"eligible": False, "reason": "real_reply_after_last_outbound",
                    "cadence_policy_owner": owner}
        return {"eligible": False, "reason": "cadence_owned_elsewhere",
                "cadence_policy_owner": owner}

    if _has_active_opportunity(conn, customer_id):
        return {"eligible": False, "reason": "active_opportunity_exists"}
    if _has_open_task(conn, customer_id):
        return {"eligible": False, "reason": "open_task_exists"}
    held=_commercial_research_hold(conn,customer_id)
    if held:
        return {"eligible":False,"reason":held["reason"],
                "commercial_review":held}
    if _has_active_outbox(conn, customer_id):
        return {"eligible": False, "reason": "active_outbox_exists"}
    history = _outbound_history(conn, customer_id)
    if not history:
        return {"eligible": False, "reason": "no_outbound_evidence"}
    if _reliable_reply_after(conn, customer_id, history.get("last_at")):
        return {"eligible": False, "reason": "real_reply_after_last_outbound"}
    now = _now(as_of)
    policy = CV3.policy_for(conn, customer)
    stage = _stage_for(history, now, customer, policy)
    # A newer confirmed send may supersede a D7-10 task despite timezone /
    # workday rounding. Never recreate the same already-consumed stage.
    stage = stage_with_policy(max(stage['index'], min(4,max(1,int(min_stage_index)))), policy)
    due = _due_for(customer, history, stage)
    overlay = POLICY_V2_OVERLAY.decide(conn, customer_id, stage)
    # Until the feature flag is explicitly enabled this is shadow-only.
    if POLICY_V2_OVERLAY.enabled() and overlay.get("action") in {"suppress","reroute"}:
        return {"eligible": False, "reason": f"policy_v2_{overlay['action']}",
                "policy_v2": overlay, "customer": customer, "history": history,
                "stage": stage, "due_date": due}
    return {
        "eligible": True,
        "customer": customer,
        "history": history,
        "stage": stage,
        "due_date": due,
        "as_of": now.strftime("%Y-%m-%d %H:%M:%S"),
        "policy_v2": overlay,
        "cadence_policy": policy,
    }


def ensure_customer_task(
    conn,
    customer_id: str,
    *,
    as_of: datetime.datetime | None = None,
    actor: str = "cadence_worker",
    source_task_id: str | None = None,
    min_stage_index: int = 1,
) -> dict[str, Any]:
    plan = plan_customer(conn, customer_id, as_of=as_of,
                         min_stage_index=min_stage_index)
    if not plan.get("eligible"):
        return {"created": False, **plan}
    customer = plan["customer"]
    history = plan["history"]
    stage = plan["stage"]
    due = plan["due_date"]
    followup_channel = str(history.get("last_channel") or "email").lower()
    if followup_channel not in {"email", "whatsapp"}:
        followup_channel = "email"
    policy = plan.get("cadence_policy") or {}
    note_lines = [
        f"【系统节奏任务 {VERSION}】{stage['label']} 节点。",
        f"首次触达：{history['first_at']}；最近外发：{history['last_at']}；已记录外发 {history['count']} 次。",
        f"跟进渠道：{followup_channel}（沿用最近一次真实成功外发渠道）。",
        "到期时先由 Worker 核验真实回复、退信、现有草稿/排程和新增证据；只有满足门禁时才可生成待审批草稿。",
        "系统不会自动批准、排程或发送。",
    ]
    if policy.get("stamped"):
        note_lines.append(
            f"节奏 v3：客户等级 {policy['tier']}（{policy.get('tier_source')}），市场 {policy.get('market')}；"
            f"本步目标：{CV3.STEP_PURPOSE.get(int(stage['index']), '')}。"
            f"{CV3.stamp(policy)}{CV3.step_marker(stage['index'])}")
    note = "\n".join(note_lines)
    is_send = bool(stage["is_send"])
    task_result = C.add_structured_task(
        conn,
        IdGen(conn, "tasks", "TSK"),
        customer_id,
        action=stage["action"],
        due_date=due,
        event_id=history.get("last_event_id"),
        kind=stage["kind"],
        priority=stage["priority"],
        note=note,
        is_send=is_send,
        task_type=stage["task_type"],
        trigger_type="no_reply_at" if is_send else "due_at",
        trigger_at=due,
        attempt_index=min(int(history.get("count") or 0), 4),
        max_attempts=4 if is_send else None,
        requires_approval=is_send,
        auto_policy=("prepare_whatsapp" if is_send and followup_channel == "whatsapp" else stage["auto_policy"]),
        policy=_task_policy(stage, channel=followup_channel),
        source_task_id=source_task_id,
        source_event_id=history.get("last_event_id"),
        worker_state="pending",
        next_worker_at=due,
        return_created=True,
    )
    if not task_result:
        return {"created": False, "reason": "task_not_created", **plan}
    tid, created = task_result
    if not created:
        return {
            "created": False,
            "reason": "exact_task_already_exists",
            "task_id": tid,
            "customer_id": customer_id,
            "customer_name": customer.get("name"),
            "stage": stage["label"],
            "due_date": due,
            "task_type": stage["task_type"],
            "is_send": is_send,
        }
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason=f"{VERSION}: 自动补齐客户跟进周期 {stage['label']}", actor=actor,
    )
    return {
        "created": True,
        "task_id": tid,
        "customer_id": customer_id,
        "customer_name": customer.get("name"),
        "stage": stage["label"],
        "due_date": due,
        "task_type": stage["task_type"],
        "is_send": is_send,
    }



def reconcile_quiet_close_invalidations(conn, *, actor: str = "cadence_worker") -> dict[str, Any]:
    """Repair already-materialized quiet-close Tasks after replies/opportunities exist."""
    rows = conn.execute(
        """SELECT * FROM tasks
           WHERE status='open' AND kind='waiting' AND COALESCE(is_send,0)=0
           ORDER BY customer_id,id"""
    ).fetchall()
    closed: list[str] = []
    reply_triggered: list[str] = []
    opportunity_triggered: list[str] = []
    seen_customers: set[str] = set()
    for raw in rows:
        task = dict(raw)
        if not _is_quiet_close_task(task):
            continue
        customer_id = str(task.get("customer_id") or "")
        if not customer_id or customer_id in seen_customers:
            continue
        seen_customers.add(customer_id)
        opp = conn.execute(
            """SELECT id,updated_at FROM sales_opportunities
               WHERE customer_id=? AND stage NOT IN ('won','lost')
               ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if opp:
            result = close_quiet_close_tasks(
                conn, customer_id, trigger_type="opportunity", trigger_id=opp["id"],
                trigger_at=opp["updated_at"], actor=actor,
            )
            ids = result.get("closed") or []
            closed.extend(ids)
            opportunity_triggered.extend(ids)
            continue
        anchor = str(task.get("created_at") or "")
        source_ref = str(task.get("source_event_id") or task.get("event_id") or "")
        if source_ref:
            event = conn.execute(
                "SELECT occurred_at_bj FROM events WHERE id=? AND customer_id=?",
                (source_ref, customer_id),
            ).fetchone()
            if event and str(event["occurred_at_bj"] or ""):
                anchor = str(event["occurred_at_bj"])
        reply = conn.execute(
            """SELECT id,occurred_at_bj FROM events
               WHERE customer_id=? AND direction IN ('in','inbound')
                 AND event_type IN ('客户回复','reply','inbound_reply','email_reply','whatsapp_reply')
                 AND COALESCE(occurred_at_bj,'')>?
               ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
            (customer_id, anchor),
        ).fetchone()
        if not reply:
            continue
        result = close_quiet_close_tasks(
            conn, customer_id, trigger_type="reply", trigger_id=reply["id"],
            trigger_at=reply["occurred_at_bj"], actor=actor,
        )
        ids = result.get("closed") or []
        closed.extend(ids)
        reply_triggered.extend(ids)
    return {
        "closed": sorted(set(closed)),
        "reply_triggered": sorted(set(reply_triggered)),
        "opportunity_triggered": sorted(set(opportunity_triggered)),
    }

def reconcile_all(
    conn,
    *,
    limit: int = 1000,
    as_of: datetime.datetime | None = None,
    actor: str = "cadence_worker",
) -> dict[str, Any]:
    import cadence_business_day_repair_service as WORKDAY_REPAIR
    import cadence_due_draft_service as DUE_DRAFT
    workday_repair = WORKDAY_REPAIR.reconcile(conn, dry_run=False, actor=actor)
    premature_drafts = DUE_DRAFT.retract_premature(conn, dry_run=False, actor=actor)
    quiet_reconciled = reconcile_quiet_close_invalidations(conn, actor=actor)
    repaired = repair_sent_legacy_statuses(conn, actor=actor)
    import cadence_policy_owner_service as CADENCE_OWNER
    ownership = CADENCE_OWNER.reconcile(conn, dry_run=False, actor=actor)

    ids = [
        str(r["id"]) for r in conn.execute(
            """SELECT id FROM customers
               WHERE excluded=0 AND COALESCE(merged_into,'')=''
                 AND status IN ('已发邮件','已发WhatsApp','已双渠道发送')
               ORDER BY id LIMIT ?""",
            (max(1, min(int(limit or 1000), 5000)),),
        ).fetchall()
    ]
    created = []
    skipped: dict[str, int] = {}
    for customer_id in ids:
        out = ensure_customer_task(conn, customer_id, as_of=as_of, actor=actor)
        if out.get("created"):
            created.append(out)
        else:
            reason = str(out.get("reason") or "not_eligible")
            skipped[reason] = skipped.get(reason, 0) + 1
    return {
        "version": VERSION,
        "repaired_statuses": repaired,
        "quiet_close_reconciled": quiet_reconciled,
        "workday_repair": workday_repair,
        "policy_ownership_reconciliation": ownership,
        "premature_drafts": premature_drafts,
        "created": created,
        "counts": {
            "repaired_statuses": len(repaired),
            "quiet_close_closed": len(quiet_reconciled.get("closed") or []),
            "created_tasks": len(created),
            "send_followups": sum(1 for x in created if x.get("is_send")),
            "low_frequency": sum(1 for x in created if not x.get("is_send")),
        },
        "skipped": skipped,
        "safety": {
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
        },
    }
