"""Weekly per-market & per-employee outreach calibration + acceptance metrics.

Implements Phase 2 Plan §7 and §3 acceptance metrics:
- Per-market & per-employee rates per 100 sent emails: real replies, positive
  replies, inquiries, quotes, samples, won deals;
- Hot-lead turnaround time (inbound reply -> draft created, in hours);
- Overdue (>7 days) actionable follow-up count;
- Max deferred wait days (fairness check for rotation across C/D tiers);
- Payment timeliness anomalies (`payment_on_time = 0` on quotes/opportunities);
- Empirical-Bayes shrinkage calibration for per-market `q_pay` and progression
  probability (small-sample markets shrink toward defaults so 1-2 customers
  cannot skew a country).

Default mode is read-only (`apply=False`). Writing `market_profiles.json`
happens only on explicit `apply=True` or via `maybe_run_weekly(..., apply=True)`
at most once per ISO week. Never approves, schedules, or sends any message.
"""
from __future__ import annotations

import datetime
import json
import os
import statistics
import tempfile
from pathlib import Path
from typing import Any

import daily_outreach_planner as PLANNER
import market_profile_policy as MARKET
import outreach_priority_service as SCORE

VERSION = "outreach-weekly-calibration-v1-20261203"
PRIOR_PAYMENT_STRENGTH = 8.0
PRIOR_PROGRESS_STRENGTH = 20.0
Q_PAY_MIN = 0.5
Q_PAY_MAX = 1.2


def _now(value: datetime.datetime | None = None) -> datetime.datetime:
    if value is not None:
        return value.replace(tzinfo=None) if value.tzinfo else value
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    except Exception:
        return datetime.datetime.now()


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


def _safe(conn, sql: str, params: tuple = ()) -> list:
    try:
        return conn.execute(sql, params).fetchall()
    except Exception:
        if getattr(conn, "_is_pg_compat", False):
            try:
                conn.rollback()
            except Exception:
                pass
        return []


def _per_100(count: int, sent: int) -> float | None:
    if sent <= 0:
        return None
    return round(count * 100.0 / sent, 2)


def _shrunk_q_pay(base_q: float, *, on_time: int, overdue: int,
                  prior_strength: float = PRIOR_PAYMENT_STRENGTH) -> float:
    """Empirical-Bayes shrinkage of payment reliability onto [Q_PAY_MIN, Q_PAY_MAX]."""
    total = int(on_time) + int(overdue)
    if total <= 0:
        return round(min(Q_PAY_MAX, max(Q_PAY_MIN, float(base_q))), 3)
    # Map base_q in [0.5, 1.2] -> prior on-time probability in [0.2, 0.95]
    prior_rate = min(0.95, max(0.2, (float(base_q) - 0.4) / 0.8))
    post_rate = (prior_rate * prior_strength + float(on_time)) / (prior_strength + float(total))
    # Map posterior on-time rate back to q_pay in [0.55, 1.18]
    raw_q = 0.45 + post_rate * 0.75
    # Blend conservatively toward base_q when sample size is small
    weight = total / (total + prior_strength)
    calibrated = float(base_q) * (1.0 - weight) + raw_q * weight
    return round(min(Q_PAY_MAX, max(Q_PAY_MIN, calibrated)), 3)


def _shrunk_rate(observed: int, sent: int, prior_rate: float = 0.05,
                 prior_strength: float = PRIOR_PROGRESS_STRENGTH) -> float:
    return round((prior_rate * prior_strength + float(observed)) / (prior_strength + float(max(0, sent))), 4)


def _shrunk_progress_multiplier(
    observed: int,
    sent: int,
    *,
    prior_rate: float = 0.05,
    prior_strength: float = PRIOR_PROGRESS_STRENGTH,
) -> float:
    """Map shrunk market progression rate onto a bounded [0.85, 1.15] multiplier."""
    if sent <= 0:
        return 1.0
    post = (prior_rate * prior_strength + float(observed)) / (prior_strength + float(sent))
    ratio = post / prior_rate
    # Damp deviations conservatively so small markets stay close to 1.0.
    mult = 1.0 + (ratio - 1.0) * 0.25
    return round(min(1.15, max(0.85, mult)), 3)


def compute_report(
    conn,
    *,
    days: int = 30,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Compute read-only weekly acceptance metrics + per-market calibration."""
    now = _now(now)
    days = max(7, min(int(days or 30), 365))
    since = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    overdue_cutoff = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    cust_map: dict[str, dict[str, Any]] = {}
    for r in _safe(conn, "SELECT id, country, owner_user_id FROM customers WHERE excluded=0 AND COALESCE(merged_into,'')=''"):
        cid, country, owner = r[0], r[1], r[2] or "unassigned"
        iso = MARKET.iso2(country) or "--"
        cust_map[cid] = {"iso2": iso, "owner": owner}

    def _bucket() -> dict[str, Any]:
        return {
            "sent_emails": 0,
            "replies": 0,
            "positive_replies": 0,
            "inquiries": 0,
            "quotes": 0,
            "samples": 0,
            "won_deals": 0,
            "payment_on_time": 0,
            "payment_overdue": 0,
        }

    by_market: dict[str, dict[str, Any]] = {}
    by_owner: dict[str, dict[str, Any]] = {}

    def _inc(cid: str, field: str, delta: int = 1):
        info = cust_map.get(cid)
        if not info:
            return
        iso, owner = info["iso2"], info["owner"]
        by_market.setdefault(iso, _bucket())[field] += delta
        by_owner.setdefault(owner, _bucket())[field] += delta

    # 1. Sent emails
    for r in _safe(
        conn,
        "SELECT customer_id, COUNT(*) FROM email_outbox WHERE status='sent' AND COALESCE(sent_at,'')>=? GROUP BY customer_id",
        (since,),
    ):
        _inc(r[0], "sent_emails", int(r[1]))

    # 2. Real customer replies & positive / inquiry signals
    for r in _safe(
        conn,
        """SELECT i.customer_id, COALESCE(a.suggested_intent,''), COALESCE(a.requested_actions_json,'')
           FROM email_inbound i
           LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
           WHERE i.kind='reply' AND i.match_status='applied'
             AND i.ai_ignored_at IS NULL
             AND COALESCE(i.received_at_bj,i.created_at,'')>=?""",
        (since,),
    ):
        cid, intent, actions = r[0], str(r[1] or "").lower(), str(r[2] or "").lower()
        _inc(cid, "replies", 1)
        if intent in ("inquiry", "quote_request", "sample_request", "positive", "interested", "referral", "rfq"):
            _inc(cid, "positive_replies", 1)
        if intent in ("inquiry", "quote_request", "rfq") or "quote" in actions:
            _inc(cid, "inquiries", 1)

    # 3. Quotes & payment records on quotes
    for r in _safe(
        conn,
        "SELECT customer_id, payment_on_time FROM quotes WHERE COALESCE(created_at,'')>=?",
        (since,),
    ):
        _inc(r[0], "quotes", 1)
    for r in _safe(
        conn,
        "SELECT customer_id, payment_on_time FROM quotes WHERE payment_on_time IS NOT NULL",
    ):
        _inc(r[0], "payment_on_time" if int(r[1]) == 1 else "payment_overdue", 1)

    # 4. Samples
    for r in _safe(
        conn,
        "SELECT customer_id FROM opportunity_samples WHERE COALESCE(created_at,'')>=?",
        (since,),
    ):
        _inc(r[0], "samples", 1)

    # 5. Won deals & payment records on opportunities
    for r in _safe(
        conn,
        "SELECT customer_id FROM sales_opportunities WHERE stage='won' AND COALESCE(closed_at,updated_at,'')>=?",
        (since,),
    ):
        _inc(r[0], "won_deals", 1)
    for r in _safe(
        conn,
        "SELECT customer_id, payment_on_time FROM sales_opportunities WHERE payment_on_time IS NOT NULL",
    ):
        _inc(r[0], "payment_on_time" if int(r[1]) == 1 else "payment_overdue", 1)

    # 6. Hot-lead inbound -> draft turnaround (hours)
    turnaround_hours: list[float] = []
    for r in _safe(
        conn,
        """SELECT COALESCE(i.received_at_bj,i.created_at), MIN(o.created_at)
           FROM email_inbound i
           JOIN email_outbox o ON o.reply_to_inbound_id=i.id
           WHERE i.kind='reply' AND i.match_status='applied'
             AND COALESCE(i.received_at_bj,i.created_at,'')>=?
           GROUP BY i.id, i.received_at_bj, i.created_at""",
        (since,),
    ):
        t0, t1 = _dt(r[0]), _dt(r[1])
        if t0 and t1 and t1 >= t0:
            turnaround_hours.append(round((t1 - t0).total_seconds() / 3600.0, 2))

    # 7. Overdue > 7d actionable follow-ups (excluding already-drafted/needs_human/loop_frozen)
    overdue_7d_rows = _safe(
        conn,
        """SELECT c.owner_user_id, COUNT(*)
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND COALESCE(t.kind,'')<>'waiting'
             AND (COALESCE(t.is_send,0)=1 OR t.task_type IN ('lanjing_development_followup','first_touch','prospect_post_promotion_v3'))
             AND COALESCE(t.due_date,'')<>'' AND t.due_date<=?
             AND COALESCE(t.processing_state,'') NOT IN ('loop_frozen','awaiting_approval','scheduled','sent','needs_human')
             AND NOT EXISTS (
                 SELECT 1 FROM email_outbox eo
                 WHERE eo.task_id=t.id AND eo.status IN ('awaiting_approval','approved','scheduled','sending')
             )
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
           GROUP BY c.owner_user_id""",
        (overdue_cutoff,),
    )
    overdue_7d_by_owner = {str(r[0] or "unassigned"): int(r[1]) for r in overdue_7d_rows}

    # 8. Max deferred wait days from current planner snapshot (fairness check)
    max_deferred_days_by_owner: dict[str, int] = {}
    owners = sorted({v["owner"] for v in cust_map.values() if v["owner"] != "unassigned"})
    for uid in owners:
        try:
            plan = PLANNER.build_plan(conn, owner_user_id=uid, now=now)
            max_wait = 0
            for item in plan.get("deferred") or []:
                due = _dt(item.get("due_date"))
                if due and due < now:
                    max_wait = max(max_wait, (now - due).days)
            max_deferred_days_by_owner[uid] = max_wait
        except Exception:
            max_deferred_days_by_owner[uid] = 0

    def _enrich_metrics(b: dict[str, Any]) -> dict[str, Any]:
        s = int(b["sent_emails"])
        return {
            **b,
            "per_100": {
                "replies": _per_100(b["replies"], s),
                "positive_replies": _per_100(b["positive_replies"], s),
                "inquiries": _per_100(b["inquiries"], s),
                "quotes": _per_100(b["quotes"], s),
                "samples": _per_100(b["samples"], s),
                "won_deals": _per_100(b["won_deals"], s),
            },
        }

    markets_out: dict[str, Any] = {}
    recommended_overrides: dict[str, dict[str, Any]] = {}
    for iso, bucket in sorted(by_market.items()):
        if iso == "--":
            markets_out[iso] = _enrich_metrics(bucket)
            continue
        # Always anchor shrinkage to the immutable region default (never to an
        # already-overridden market_profiles.json value) so repeated weekly
        # runs over the same 90-day window are strictly idempotent.
        default_prof = MARKET.default_profile_for(iso)
        live_prof = MARKET.profile_for(iso)
        base_q = float(default_prof.get("q_pay") or 0.9)
        cal_q = _shrunk_q_pay(
            base_q,
            on_time=bucket["payment_on_time"],
            overdue=bucket["payment_overdue"],
        )
        progress_events = bucket["replies"] + bucket["quotes"] + bucket["won_deals"]
        progress_prob = _shrunk_rate(progress_events, bucket["sent_emails"])
        progress_mult = _shrunk_progress_multiplier(progress_events, bucket["sent_emails"])
        pay_n = bucket["payment_on_time"] + bucket["payment_overdue"]
        markets_out[iso] = {
            **_enrich_metrics(bucket),
            "region": default_prof.get("region"),
            "default_q_pay": base_q,
            "current_q_pay": float(live_prof.get("q_pay") or base_q),
            "calibrated_q_pay": cal_q,
            "calibrated_progress_rate": progress_prob,
            "calibrated_progress_multiplier": progress_mult,
            "payment_sample_size": pay_n,
        }
        patch: dict[str, Any] = {}
        if pay_n >= 2 and abs(cal_q - base_q) >= 0.01:
            patch["q_pay"] = cal_q
        if bucket["sent_emails"] >= 10 and abs(progress_mult - 1.0) >= 0.01:
            patch["progress_multiplier"] = progress_mult
        if patch:
            recommended_overrides[iso] = patch

    owners_out = {
        uid: {
            **_enrich_metrics(bucket),
            "overdue_gt_7d": overdue_7d_by_owner.get(uid, 0),
            "max_deferred_wait_days": max_deferred_days_by_owner.get(uid, 0),
        }
        for uid, bucket in sorted(by_owner.items())
    }

    return {
        "ok": True,
        "version": VERSION,
        "generated_at_bj": now.strftime("%Y-%m-%d %H:%M"),
        "iso_week": f"{now.isocalendar().year}-W{now.isocalendar().week:02d}",
        "window_days": days,
        "acceptance": {
            "hot_lead_draft_turnaround_hours": {
                "count": len(turnaround_hours),
                "median": round(statistics.median(turnaround_hours), 2) if turnaround_hours else None,
                "mean": round(sum(turnaround_hours) / len(turnaround_hours), 2) if turnaround_hours else None,
            },
            "overdue_gt_7d_total": sum(overdue_7d_by_owner.values()),
            "overdue_gt_7d_by_owner": overdue_7d_by_owner,
            "max_deferred_wait_days_by_owner": max_deferred_days_by_owner,
            "payment_anomalies_total": sum(b["payment_overdue"] for b in by_market.values()),
        },
        "by_owner": owners_out,
        "by_market": markets_out,
        "recommended_overrides": recommended_overrides,
        "send_permission": "none",
    }


def apply_calibration(
    conn,
    *,
    days: int = 90,
    now: datetime.datetime | None = None,
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Persist shrunk q_pay calibration overrides atomically to market_profiles.json."""
    report = compute_report(conn, days=days, now=now)
    path = target_path or MARKET._override_path()
    if path is None:
        return {**report, "applied": False, "reason": "no_override_path"}
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    markets = dict(existing.get("markets") or {}) if isinstance(existing.get("markets"), dict) else {}
    # Refresh calibration-owned fields cleanly without wiping manual overrides
    for iso in list(markets.keys()):
        if not isinstance(markets[iso], dict):
            continue
        entry = dict(markets[iso])
        patch = report["recommended_overrides"].get(iso) or {}
        for field in ("q_pay", "progress_multiplier"):
            if field in patch:
                entry[field] = patch[field]
            elif iso in report["by_market"]:
                entry.pop(field, None)
        if entry:
            markets[iso] = entry
        else:
            markets.pop(iso, None)
    for iso, patch in report["recommended_overrides"].items():
        merged = dict(markets.get(iso) or {})
        merged.update(patch)
        markets[iso] = merged
    payload = {
        **existing,
        "version": VERSION,
        "last_calibrated_week": report["iso_week"],
        "last_calibrated_at_bj": report["generated_at_bj"],
        "markets": markets,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".market_profiles.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {**report, "applied": True, "path": str(path)}


def maybe_run_weekly(
    conn,
    *,
    now: datetime.datetime | None = None,
    target_path: Path | None = None,
) -> dict[str, Any]:
    """Run calibration at most once per ISO week when enabled."""
    now = _now(now)
    iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
    path = target_path or MARKET._override_path()
    if path and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("last_calibrated_week") == iso_week:
                return {"ok": True, "skipped": "already_calibrated_this_week", "iso_week": iso_week}
        except (OSError, ValueError):
            pass
    return apply_calibration(conn, days=90, now=now, target_path=path)
