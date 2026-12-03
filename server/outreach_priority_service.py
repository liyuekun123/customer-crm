"""Explainable outreach priority scoring (daily outreach plan v1, 2026-12-03).

Priority = (V customer value + P progress probability + U urgency) x Q_pay
           - F fatigue

Read-only: never writes customers/tasks, never grants approval or send
permission. Market payment quality only re-weights; it never excludes.
"""
from __future__ import annotations

import datetime
import re
from typing import Any, Iterable

import market_profile_policy as MARKET

VERSION = "outreach-priority-v1-20261203"

HOT_STATUSES = {"已回复", "报价中", "寄样中", "谈判中"}
STOP_STATUSES = ("暂停", "停止联系", "不再开发", "无效联系人", "终止开发", "排除", "禁联")
REPLY_EVENT_TYPES = ("客户回复", "reply", "inbound_reply", "email_reply", "whatsapp_reply")
FIRST_TOUCH_TASK_TYPES = {"first_touch", "prospect_post_promotion_v3", "lanjing_development_activate",
                          "manual_wechat_first_touch_review"}
NURTURE_TASK_TYPES = {"low_frequency_review"}

_GOOD_FIT = re.compile(r"masterbatch|compound|manufactur|母粒|改性|配混|生产商|converter", re.I)
_TRADE_FIT = re.compile(r"distribut|trader|贸易|经销", re.I)
_LOW_FIT = re.compile(r"directory|marketplace|platform|consult|logistics|黄页|平台|咨询|物流|服务商", re.I)
_ROLE_POINTS = (
    (re.compile(r"采购|purchas|procure|buyer|sourcing|supply chain", re.I), 10, "procurement"),
    (re.compile(r"技术|研发|r&d|technical|lab|formulat", re.I), 7, "technical"),
    (re.compile(r"老板|管理层|owner|founder|ceo|director|general manager|md\b", re.I), 6, "management"),
    (re.compile(r"商务|销售|sales|general|info", re.I), 2, "gateway"),
)


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).replace("T", " ")[:19])
    except ValueError:
        try:
            return datetime.datetime.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def _chunks(values: list[str], size: int = 200) -> Iterable[list[str]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _safe_rows(conn, sql: str, params: tuple) -> list:
    try:
        return conn.execute(sql, params).fetchall()
    except Exception:
        # Optional tables can be absent in minimal schemas; scoring degrades
        # to fewer signals rather than failing the planner.
        return []


def load_signals(conn, customer_ids: Iterable[str], *, now: datetime.datetime) -> dict[str, dict]:
    ids = sorted({str(x) for x in customer_ids if x})
    out: dict[str, dict] = {cid: {"open_opportunity": 0, "active_sample": 0, "quotes": 0,
                                  "last_quote_at": None, "replies": 0, "last_reply_at": None,
                                  "clicks": 0, "open_windows": 0, "touches_30d": 0,
                                  "sent_touches": 0, "bounced_contacts": 0,
                                  "best_role": None, "role_points": 0,
                                  "has_verified_whatsapp": False, "whatsapp_number": None,
                                  "payment_on_time_count": 0, "payment_overdue_count": 0,
                                  "actual_payment_terms": None}
                            for cid in ids}
    since = (now - datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    for chunk in _chunks(ids):
        marks = ",".join("?" for _ in chunk)
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n FROM sales_opportunities
                WHERE customer_id IN ({marks}) AND stage NOT IN ('won','lost') GROUP BY customer_id""",
                            tuple(chunk)):
            out[r[0]]["open_opportunity"] = int(r[1])
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n FROM opportunity_samples
                WHERE customer_id IN ({marks})
                  AND COALESCE(status,'') NOT IN ('cancelled','completed','rejected')
                GROUP BY customer_id""", tuple(chunk)):
            out[r[0]]["active_sample"] = int(r[1])
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n,MAX(created_at) m FROM quotes
                WHERE customer_id IN ({marks}) GROUP BY customer_id""", tuple(chunk)):
            out[r[0]]["quotes"], out[r[0]]["last_quote_at"] = int(r[1]), r[2]
        types = ",".join("?" for _ in REPLY_EVENT_TYPES)
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n,MAX(occurred_at_bj) m FROM events
                WHERE customer_id IN ({marks}) AND direction IN ('in','inbound')
                  AND event_type IN ({types}) GROUP BY customer_id""",
                            (*chunk, *REPLY_EVENT_TYPES)):
            out[r[0]]["replies"], out[r[0]]["last_reply_at"] = int(r[1]), r[2]
        for r in _safe_rows(conn, f"""SELECT e.customer_id,
                       SUM(CASE WHEN COALESCE(g.qualified_clicks,0)>0 THEN 1 ELSE 0 END) c,
                       SUM(COALESCE(g.unique_open_windows,0)) o
                FROM email_engagement_rollups g JOIN email_outbox e ON e.id=g.email_id
                WHERE e.customer_id IN ({marks}) GROUP BY e.customer_id""", tuple(chunk)):
            out[r[0]]["clicks"], out[r[0]]["open_windows"] = int(r[1] or 0), int(r[2] or 0)
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n FROM email_outbox
                WHERE customer_id IN ({marks}) AND status='sent' AND COALESCE(sent_at,'')>=?
                GROUP BY customer_id""", (*chunk, since)):
            out[r[0]]["touches_30d"] = int(r[1])
        for r in _safe_rows(conn, f"""SELECT customer_id,COUNT(*) n FROM email_outbox
                WHERE customer_id IN ({marks}) AND status='sent'
                GROUP BY customer_id""", tuple(chunk)):
            out[r[0]]["sent_touches"] = int(r[1])
        for r in _safe_rows(conn, f"""SELECT customer_id,payment_on_time,actual_payment_terms
                FROM quotes WHERE customer_id IN ({marks})
                  AND (payment_on_time IS NOT NULL OR COALESCE(actual_payment_terms,'')<>'')""",
                            tuple(chunk)):
            sig = out[r[0]]
            if r[1] is not None:
                if int(r[1]) == 1:
                    sig["payment_on_time_count"] += 1
                elif int(r[1]) == 0:
                    sig["payment_overdue_count"] += 1
            if r[2] and not sig["actual_payment_terms"]:
                sig["actual_payment_terms"] = str(r[2]).strip()
        for r in _safe_rows(conn, f"""SELECT customer_id,payment_on_time,actual_payment_terms
                FROM sales_opportunities WHERE customer_id IN ({marks})
                  AND (payment_on_time IS NOT NULL OR COALESCE(actual_payment_terms,'')<>'')""",
                            tuple(chunk)):
            sig = out[r[0]]
            if r[1] is not None:
                if int(r[1]) == 1:
                    sig["payment_on_time_count"] += 1
                elif int(r[1]) == 0:
                    sig["payment_overdue_count"] += 1
            if r[2] and not sig["actual_payment_terms"]:
                sig["actual_payment_terms"] = str(r[2]).strip()
        for r in _safe_rows(conn, f"""SELECT customer_id,role_class,role,email_status,
                       COALESCE(is_do_not_send,0) dns,whatsapp,verify_result FROM contacts
                WHERE customer_id IN ({marks})""", tuple(chunk)):
            sig = out[r[0]]
            status = str(r[3] or "").lower()
            if status in ("bounced", "invalid", "退信", "无效"):
                sig["bounced_contacts"] += 1
                continue
            if int(r[4] or 0):
                continue
            wa_num = str(r[5] or "").strip()
            verify_res = str(r[6] or "").strip()
            if wa_num and verify_res not in ("退信", "无MX", "语法非法", "封禁") and not sig["has_verified_whatsapp"]:
                sig["has_verified_whatsapp"] = True
                sig["whatsapp_number"] = wa_num
            text = f"{r[1] or ''} {r[2] or ''}"
            for pattern, points, label in _ROLE_POINTS:
                if pattern.search(text) and points > sig["role_points"]:
                    sig["role_points"], sig["best_role"] = points, label
                    break
    return out


def is_hot(customer: dict, sig: dict, *, now: datetime.datetime) -> bool:
    last_out = _dt(customer.get("last_touch_at"))
    last_reply = _dt(sig.get("last_reply_at"))
    recent_quote = _dt(sig.get("last_quote_at"))
    return bool(
        sig.get("open_opportunity") or sig.get("active_sample")
        or str(customer.get("status") or "") in HOT_STATUSES
        or (last_reply and (not last_out or last_reply > last_out))
        or (recent_quote and (now - recent_quote).days <= 60))


def tier_for(customer: dict, sig: dict, *, now: datetime.datetime) -> tuple[str, str]:
    manual = str(customer.get("account_tier") or "").strip().upper()
    if manual in ("A", "B", "C", "D"):
        return manual, "manual_account_tier"
    if is_hot(customer, sig, now=now) or sig.get("quotes") or sig.get("clicks"):
        return "A", "engagement_or_commercial_signal"
    if _LOW_FIT.search(str(customer.get("customer_type") or "")):
        return "C", "low_fit_customer_type"
    grade = str(customer.get("priority") or "").strip().upper()
    if grade in ("A", "B", "C", "D"):
        return grade, "sop_priority_grade"
    return "B", "default"


def lane_for(task: dict, customer: dict, sig: dict, tier: str, *, now: datetime.datetime) -> str:
    if is_hot(customer, sig, now=now):
        return "L0"
    task_type = str(task.get("task_type") or "")
    if task_type in FIRST_TOUCH_TASK_TYPES or not customer.get("first_touch_at"):
        return "L2"
    if tier in ("C", "D") or task_type in NURTURE_TASK_TYPES:
        return "L3"
    return "L1"


def score(task: dict, customer: dict, sig: dict, *, now: datetime.datetime,
          profile: dict | None = None) -> dict[str, Any]:
    profile = profile or MARKET.profile_for(customer.get("country"))
    tier, tier_source = tier_for(customer, sig, now=now)
    lane = lane_for(task, customer, sig, tier, now=now)
    reasons: list[str] = []
    # V: customer value
    v = 15.0
    v += {"A": 12, "B": 6, "C": -4, "D": -10}.get(str(customer.get("priority") or "").upper(), 0)
    ctype = str(customer.get("customer_type") or "")
    if _LOW_FIT.search(ctype):
        v -= 10; reasons.append("low_fit_type")
    elif _GOOD_FIT.search(ctype):
        v += 6; reasons.append("producer_fit")
    elif _TRADE_FIT.search(ctype):
        v += 3
    try:
        v += min(10.0, max(0.0, float(customer.get("score") or 0) * 0.1))
    except (TypeError, ValueError):
        pass
    # P: progress probability
    status = str(customer.get("status") or "")
    p = 25.0 if status in HOT_STATUSES else 12.0 if status == "跟进中" else 6.0 if status.startswith("已发") else 4.0
    p += sig.get("role_points") or 0
    if sig.get("best_role"):
        reasons.append(f"contact_{sig['best_role']}")
    if sig.get("clicks"):
        p += 10; reasons.append("clicked")
    elif (sig.get("open_windows") or 0) >= 2:
        p += 2  # opens are a weak signal (privacy proxies inflate them)
    if sig.get("replies"):
        p += 8; reasons.append("has_replied_before")
    try:
        progress_mult = min(1.15, max(0.85, float(profile.get("progress_multiplier") or 1.0)))
    except (TypeError, ValueError):
        progress_mult = 1.0
    p *= progress_mult
    # U: urgency
    u = 0.0
    if lane == "L0":
        u += 40; reasons.append("hot_lead")
    elif sig.get("quotes"):
        u += 15
    due = _dt(task.get("due_date"))
    if due and due < now:
        overdue = (now - due).days
        u += min(10, overdue) * 1.5
        if overdue:
            reasons.append(f"overdue_{overdue}d")
    last_touch = _dt(customer.get("last_touch_at"))
    if last_touch:
        u += min(6.0, max(0.0, (now - last_touch).days / 10.0))  # fair rotation aging
    # F: fatigue
    f = max(0, int(sig.get("touches_30d") or 0) - 2) * 8 + int(sig.get("bounced_contacts") or 0) * 5
    if f:
        reasons.append("fatigue")
    q_pay = float(profile.get("q_pay") or 0.9)
    q_pay_source = "market_default"
    if int(sig.get("payment_overdue_count") or 0) > 0:
        q_pay = round(max(0.55, min(q_pay, 0.7)), 3)
        q_pay_source = "customer_payment_overdue"
        reasons.append("customer_payment_overdue")
    elif int(sig.get("payment_on_time_count") or 0) > 0:
        q_pay = round(min(1.2, max(q_pay, 1.12)), 3)
        q_pay_source = "customer_payment_on_time"
        reasons.append("customer_payment_on_time")
    total = (v + p + u) * q_pay - f
    local_date = now.date()
    season = MARKET.seasonal_state(profile, local_date)
    deferred_reason = None
    if season == "lull":
        if lane in ("L2", "L3"):
            deferred_reason = "seasonal_lull"
        elif lane == "L1":
            total *= 0.6
        reasons.append("christmas_lull")
    elif season == "pre_lull" and lane in ("L1", "L2"):
        total *= 1.15
        reasons.append("pre_lull_window")
    if profile.get("quote_precondition"):
        reasons.append(profile["quote_precondition"])
    cadence_step = None
    try:
        import cadence_policy_v3 as CADENCE_V3
        cadence_step = CADENCE_V3.step_from_note(task.get("note"))
    except Exception:
        cadence_step = None
    if cadence_step is None and lane in ("L1", "L3"):
        sent_n = int(sig.get("sent_touches") or 0)
        if sent_n >= 2:
            cadence_step = min(3, sent_n)
    channel_rec = MARKET.recommend_channel(
        customer.get("country"),
        cadence_step=cadence_step,
        has_verified_whatsapp=bool(sig.get("has_verified_whatsapp")),
        whatsapp_number=sig.get("whatsapp_number"),
    )
    if channel_rec.get("recommended_channel") == "whatsapp":
        reasons.append("recommend_whatsapp")
    return {
        "version": VERSION, "score": round(total, 2), "tier": tier, "tier_source": tier_source,
        "lane": lane, "deferred_reason": deferred_reason, "reasons": reasons,
        "channel_recommendation": channel_rec,
        "breakdown": {"V": round(v, 1), "P": round(p, 1), "U": round(u, 1), "F": f,
                      "q_pay": q_pay, "q_pay_source": q_pay_source,
                      "progress_multiplier": round(progress_mult, 3)},
        "market": {"iso2": profile.get("iso2"), "group": profile.get("market_group"),
                   "region": profile.get("region"), "default_terms": profile.get("default_terms"),
                   "actual_payment_terms": sig.get("actual_payment_terms"),
                   "price_sensitivity": profile.get("price_sensitivity"),
                   "preferred_channels": profile.get("preferred_channels"),
                   "strategy_notes": profile.get("strategy_notes"), "season": season},
    }
