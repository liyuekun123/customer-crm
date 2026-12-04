"""Daily outreach planner (owner-approved plan 2026-12-03).

Decides *order* and *timing* of each employee's due outreach work under the
existing per-account pending-approval cap (unchanged, e.g. 25). It never
approves, schedules or sends, and never bypasses reply / bounce / DNC /
thread / identity / quote gates — candidates still flow through the existing
draft workers which re-check everything.

Lanes per employee and day:
  L0 hot leads (reply / RFQ / quote / sample / negotiation) — always first
  L1 A/B tier due follow-ups   ~50% of the remaining slots
  L2 first touches             ~37.5%
  L3 C/D tier / nurture        ~12.5%
Unused quota spills to the next best item. Non-L0 picks from one country are
capped at 40% of the day's non-hot slots while alternatives exist. Customers
rotate fairly through an aging bonus; nobody is reassigned between owners.

Modes (``CRM_OUTREACH_PLANNER_MODE``): ``off`` | ``shadow`` (default: compute
and expose the plan, keep existing FIFO order) | ``on`` (draft workers use the
planner order).
"""
from __future__ import annotations

import datetime
import math
import os
from typing import Any, Iterable

import market_profile_policy as MARKET
import outreach_priority_service as SCORE

VERSION = "daily-outreach-planner-v3-20261204"
LANE_SHARE = {"L1": 0.5, "L2": 0.375, "L3": 0.125}
COUNTRY_SHARE = 0.4
LOW_PRIORITY_COUNTRY_SHARE = 0.10
HORIZON_HOURS = 24
LANE_LABEL = {"L0": "热线索", "L1": "重点跟进", "L2": "新开发", "L3": "培育/激活"}
DEFAULT_ACTIVATE_DATE = "2026-12-04"


def _country_cap_for(iso: str, slots: int) -> int:
    """Single-country daily cap; low-priority markets (e.g. India) are capped at 10% (max ~2/25)."""
    n = max(1, int(slots))
    if iso in MARKET.LOW_PRIORITY_MARKETS:
        return max(1, math.floor(n * LOW_PRIORITY_COUNTRY_SHARE))
    return max(2, math.ceil(n * COUNTRY_SHARE))


def configured_mode() -> str:
    value = os.environ.get("CRM_OUTREACH_PLANNER_MODE", "shadow").strip().lower()
    return value if value in ("off", "shadow", "on", "auto") else "shadow"


def activate_date() -> datetime.date | None:
    raw = os.environ.get("CRM_OUTREACH_PLANNER_ACTIVATE_DATE", DEFAULT_ACTIVATE_DATE).strip()
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except ValueError:
        return None


def mode(now: datetime.datetime | None = None) -> str:
    cfg = configured_mode()
    if cfg != "auto":
        return cfg
    target = activate_date()
    if target is None:
        return "shadow"
    return "on" if _now(now).date() >= target else "shadow"


def _now(value: datetime.datetime | None = None) -> datetime.datetime:
    if value is not None:
        return value.replace(tzinfo=None) if value.tzinfo else value
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    except Exception:  # pragma: no cover
        return datetime.datetime.now()


_CUSTOMER_COLUMNS = ("id", "name", "country", "tz", "status", "priority", "account_tier",
                     "customer_type", "score", "first_touch_at", "last_touch_at", "owner_user_id")


def _customers(conn, ids: Iterable[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    values = sorted({str(x) for x in ids if x})
    for start in range(0, len(values), 200):
        chunk = values[start:start + 200]
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT {','.join(_CUSTOMER_COLUMNS)} FROM customers WHERE id IN ({marks})",
                tuple(chunk)).fetchall():
            item = dict(zip(_CUSTOMER_COLUMNS, tuple(row)))
            out[item["id"]] = item
    return out


def candidate_tasks(conn, *, owner_user_id: str | None, now: datetime.datetime,
                    horizon_hours: int = HORIZON_HOURS) -> list[dict]:
    """Open, customer-facing work due within the planning horizon (read-only)."""
    horizon = (now + datetime.timedelta(hours=horizon_hours)).strftime("%Y-%m-%d %H:%M:%S")
    stops = ",".join("?" for _ in SCORE.STOP_STATUSES)
    owner_sql = " AND c.owner_user_id=?" if owner_user_id else ""
    rows = conn.execute(
        f"""SELECT t.id,t.customer_id,t.task_type,t.kind,t.due_date,t.is_send,t.action,t.note
            FROM tasks t JOIN customers c ON c.id=t.customer_id
            WHERE t.status='open' AND COALESCE(t.kind,'')<>'waiting'
              AND (COALESCE(t.is_send,0)=1 OR t.task_type IN
                   ('lanjing_development_followup','first_touch','prospect_post_promotion_v3')
                   OR t.task_type LIKE 'reply%' OR t.task_type LIKE 'opportunity%'
                   OR t.task_type LIKE 'quote%' OR t.task_type LIKE 'sample%')
              AND COALESCE(t.due_date,'')<>'' AND t.due_date<=?
              AND COALESCE(t.processing_state,'') NOT IN ('loop_frozen','awaiting_approval','scheduled','sent')
              AND (COALESCE(t.processing_state,'')<>'needs_human'
                   OR t.task_type LIKE 'reply%' OR t.task_type LIKE 'opportunity%')
              AND NOT EXISTS (
                  SELECT 1 FROM email_outbox eo
                  WHERE eo.task_id=t.id
                    AND eo.status IN ('awaiting_approval','approved','scheduled','sending')
              )
              AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
              AND COALESCE(c.status,'') NOT IN ({stops}){owner_sql}
            ORDER BY t.due_date,t.id""",
        (horizon, *SCORE.STOP_STATUSES, *((owner_user_id,) if owner_user_id else ()))).fetchall()
    keys = ("id", "customer_id", "task_type", "kind", "due_date", "is_send", "action", "note")
    seen: set[str] = set()
    out = []
    for row in rows:
        task = dict(zip(keys, tuple(row)))
        # One outreach decision per customer per day: keep the earliest task.
        if task["customer_id"] in seen:
            continue
        seen.add(task["customer_id"])
        out.append(task)
    return out


def score_tasks(conn, tasks: list[dict], *, now: datetime.datetime) -> list[dict]:
    customers = _customers(conn, (t["customer_id"] for t in tasks))
    signals = SCORE.load_signals(conn, customers.keys(), now=now)
    scored = []
    for task in tasks:
        customer = customers.get(task["customer_id"])
        if not customer:
            continue
        profile = MARKET.profile_for(customer.get("country"))
        result = SCORE.score(task, customer, signals.get(customer["id"], {}), now=now,
                             profile=profile)
        scored.append({"task_id": task["id"], "customer_id": customer["id"],
                       "customer_name": customer.get("name"), "country": customer.get("country"),
                       "owner_user_id": customer.get("owner_user_id"),
                       "task_type": task.get("task_type"), "due_date": task.get("due_date"),
                       **result, "_tz": customer.get("tz")})
    scored.sort(key=lambda x: (-x["score"], str(x.get("due_date") or ""), x["task_id"]))
    return scored


def allocate(scored: list[dict], capacity: int) -> tuple[list[dict], list[dict]]:
    """Pure lane / country allocation. Returns (selected, deferred)."""
    capacity = max(0, int(capacity))
    selected: list[dict] = []
    deferred: list[dict] = []
    pool = []
    for item in scored:
        if item.get("deferred_reason"):
            deferred.append({**item, "defer": item["deferred_reason"]})
        else:
            pool.append(item)
    hot = [x for x in pool if x["lane"] == "L0"]
    cold = [x for x in pool if x["lane"] != "L0"]
    for item in hot:
        (selected if len(selected) < capacity else deferred).append(
            item if len(selected) < capacity else {**item, "defer": "capacity"})
    remaining = capacity - len(selected)
    if remaining <= 0:
        deferred.extend({**x, "defer": "capacity"} for x in cold)
        return selected, deferred
    quota = {lane: math.ceil(remaining * share) for lane, share in LANE_SHARE.items()}
    by_country: dict[str, int] = {}
    taken: set[str] = set()

    def country_key(item):
        return MARKET.iso2(item.get("country")) or "--"

    def country_limit(item):
        return _country_cap_for(country_key(item), remaining)

    def take(item):
        selected.append(item)
        taken.add(item["task_id"])
        key = country_key(item)
        by_country[key] = by_country.get(key, 0) + 1

    # Pass 1: lane quotas with the per-country cap (10% for low-priority markets, 40% default).
    for item in cold:
        if len(selected) >= capacity:
            break
        lane = item["lane"]
        if quota.get(lane, 0) <= 0 or by_country.get(country_key(item), 0) >= country_limit(item):
            continue
        quota[lane] -= 1
        take(item)
    # Pass 2: spill unused quota by score, still honouring the country cap.
    for item in cold:
        if len(selected) >= capacity:
            break
        if item["task_id"] in taken or by_country.get(country_key(item), 0) >= country_limit(item):
            continue
        take(item)
    # Pass 3: no alternatives left -> relax the country cap rather than idle.
    for item in cold:
        if len(selected) >= capacity:
            break
        if item["task_id"] not in taken:
            take({**item, "reasons": [*item.get("reasons", []), "country_cap_relaxed"]})
    for item in cold:
        if item["task_id"] not in taken:
            deferred.append({**item, "defer": "capacity"})
    return selected, deferred


def _send_window(item: dict, now: datetime.datetime) -> dict:
    try:
        import services as SV
        plan = SV.send_plan(item.get("country"), item.get("_tz"), ref=now)
        return {"local": plan.get("email_local"), "beijing": plan.get("email_bj"),
                "tz": plan.get("tz")}
    except Exception:
        return {"local": None, "beijing": None, "tz": None}


def _owner_capacity(conn, owner_user_id: str | None) -> dict:
    try:
        import approval_budget_service as ABS
        snap = ABS.snapshot(conn, owner_user_id=owner_user_id)
        cap = (snap.get("caps") or {}).get("email")
        if cap is None:
            cap = (snap.get("account_limits") or {}).get("email")
        return {"cap": cap, "pending": (snap.get("counts") or {}).get("email"),
                "remaining": (snap.get("remaining") or {}).get("email")}
    except Exception as exc:
        return {"cap": None, "pending": None, "remaining": None, "error": type(exc).__name__}


def build_plan(conn, *, owner_user_id: str | None = None, now: datetime.datetime | None = None,
               capacity: int | None = None) -> dict[str, Any]:
    now = _now(now)
    budget = _owner_capacity(conn, owner_user_id)
    daily_slots = capacity if capacity is not None else int(budget.get("cap") or 25)
    scored = score_tasks(conn, candidate_tasks(conn, owner_user_id=owner_user_id, now=now), now=now)
    selected, deferred = allocate(scored, daily_slots)
    for item in selected:
        item["send_window"] = _send_window(item, now)
    selected.sort(key=lambda x: (x["lane"] != "L0", str((x.get("send_window") or {}).get("beijing") or "9"),
                                 -x["score"]))
    for item in (*selected, *deferred):
        item.pop("_tz", None)
    lanes = {lane: sum(1 for x in selected if x["lane"] == lane) for lane in LANE_LABEL}
    countries: dict[str, int] = {}
    for item in selected:
        key = MARKET.iso2(item.get("country")) or "--"
        countries[key] = countries.get(key, 0) + 1
    remaining = budget.get("remaining")
    return {
        "version": VERSION, "mode": mode(now), "configured_mode": configured_mode(),
        "activate_on": (activate_date().isoformat() if configured_mode() == "auto" and activate_date() else None),
        "owner_user_id": owner_user_id,
        "generated_at_bj": now.strftime("%Y-%m-%d %H:%M"), "daily_slots": daily_slots,
        "approval_budget": budget,
        "backlog_note": ("审批积压已满：先审批现有草稿，新的草稿会按本计划顺序生成"
                         if remaining is not None and remaining <= 0 else None),
        "summary": {"candidates": len(scored), "selected": len(selected),
                    "deferred": len(deferred), "lanes": lanes, "countries": countries},
        "lane_labels": LANE_LABEL, "selected": selected, "deferred": deferred[:200],
        "send_permission": "none", "human_approval_required": True,
    }


def rank_index(conn, customer_ids: Iterable[str], *, now: datetime.datetime | None = None) -> dict[str, float]:
    """Customer -> planner score for re-ordering an existing worker's candidates."""
    now = _now(now)
    ids = [x for x in customer_ids if x]
    if not ids:
        return {}
    customers = _customers(conn, ids)
    signals = SCORE.load_signals(conn, customers.keys(), now=now)
    out = {}
    for cid, customer in customers.items():
        result = SCORE.score({"task_type": None, "due_date": None}, customer,
                             signals.get(cid, {}), now=now)
        bonus = 1000.0 if result["lane"] == "L0" else 0.0
        penalty = -1000.0 if result.get("deferred_reason") else 0.0
        out[cid] = result["score"] + bonus + penalty
    return out


def reorder(conn, rows: list[dict], *, customer_key: str = "customer_id",
            due_key: str = "due_date", now: datetime.datetime | None = None) -> list[dict]:
    """Planner order when mode=on; otherwise the caller's FIFO order unchanged."""
    if mode(now) != "on" or len(rows) < 2:
        return rows
    try:
        index = rank_index(conn, (r.get(customer_key) for r in rows), now=now)
    except Exception:
        return rows  # Fail open to the existing FIFO order; never block work.
    return sorted(rows, key=lambda r: (-index.get(r.get(customer_key), -1e9),
                                       str(r.get(due_key) or "")))


def reorder_with_country_cap(
    conn,
    rows: list[dict],
    *,
    customer_key: str = "customer_id",
    due_key: str | None = "due_date",
    now: datetime.datetime | None = None,
    batch_slots: int = 10,
) -> list[dict]:
    """Order first-touch / outreach candidates by planner score + 40% country cap.

    When mode!=on, returns ``rows`` untouched. When mode==on, ranks by score
    within each owner's pool and interleaves/caps any single country to at most
    ``max(2, ceil(batch_slots * COUNTRY_SHARE))`` in the head window while other
    countries exist, relaxing once no alternative country remains.
    """
    if mode(now) != "on" or len(rows) < 2:
        return rows
    try:
        now = _now(now)
        cids = [r.get(customer_key) for r in rows if r.get(customer_key)]
        customers = _customers(conn, cids)
        index = rank_index(conn, cids, now=now)
    except Exception:
        return rows
    ranked = sorted(
        rows,
        key=lambda r: (
            -index.get(r.get(customer_key), -1e9),
            str(r.get(due_key) or "") if due_key else "",
        ),
    )
    slots = max(2, int(batch_slots))
    primary: list[dict] = []
    overflow: list[dict] = []
    counts: dict[tuple[str, str], int] = {}
    for item in ranked:
        cid = item.get(customer_key)
        cust = customers.get(cid) or {}
        owner = str(cust.get("owner_user_id") or "")
        iso = MARKET.iso2(cust.get("country")) or "--"
        key = (owner, iso)
        cap = _country_cap_for(iso, slots)
        if counts.get(key, 0) < cap:
            primary.append(item)
            counts[key] = counts.get(key, 0) + 1
        else:
            overflow.append(item)
    return primary + overflow
