"""Read-only, truthful Provider usage / health accounting for acquisition.

The provider audit has request/status/model/timestamps but no tokens or billed
amounts. Do not infer costs from request counts or claim platform-wide totals.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from zoneinfo import ZoneInfo
import acquisition_provider_outcome as PROVIDER_OUTCOME
import provider_efficiency_guard as QUOTA

TZ=ZoneInfo("Asia/Shanghai")
VERSION="acquisition-provider-budget-v1"
# Applies to OPTIONAL background prospect AI only. Urgent real customer reply
# and approval-related Provider activity retains its own existing policy.
BACKGROUND_GLOBAL_SOFT_CAP=None
RECENT_FAILURE_WINDOW=10
FAILURE_TRIP_COUNT=4


def report(conn,*,as_of=None,repository=None):
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    as_of=as_of or dt.datetime.now(TZ)
    today=as_of.strftime("%Y-%m-%d")
    week=(as_of-dt.timedelta(days=7)).strftime("%Y-%m-%d")
    audit_exists=repo.available("provider_call_audit")
    rows=QUOTA.audit_rows(conn,since=week,repository=repo)[:2000] if audit_exists else []
    recent=[x for x in rows if str(x["started_at"] or "")[:10]>=today]
    counts=Counter(x["status"] for x in recent)
    tasks=Counter(x["task_name"] for x in recent)
    duration=[]
    for r in recent:
        try:
            start=dt.datetime.fromisoformat(str(r["started_at"])[:19])
            end=dt.datetime.fromisoformat(str(r["finished_at"])[:19])
            if 0<=(end-start).total_seconds()<3600:
                duration.append((end-start).total_seconds())
        except (ValueError,TypeError):pass
    latest=[x for x in recent if x["status"] in ("completed","failed") and x.get("receipt_source") not in ("cached","recovered")][:RECENT_FAILURE_WINDOW]
    failure_recent=sum(x["status"]=="failed" for x in latest)
    # Fail closed when auditing is not present: never interpret absent data
    # as proof of available AI budget.
    allowed=bool(
        audit_exists and not (len(latest)>=RECENT_FAILURE_WINDOW
                 and failure_recent>=FAILURE_TRIP_COUNT)
    )
    outcomes=PROVIDER_OUTCOME.report(conn,as_of=as_of,repository=repo)
    if outcomes["quality_circuit_tripped"]:
        allowed=False
    reason=("audit_unavailable" if not audit_exists else
                        "low_grounded_provider_yield" if outcomes["quality_circuit_tripped"] else
            "recent_provider_failures" if not allowed else
            "within_background_budget")
    return {
        "version":VERSION,"audit_available":audit_exists,
        "scope":"CRM audited Provider requests only (not entire Codex account)",
        "today_calls":len(recent),"last_7d_calls":len(rows),
        "today_completed":counts["completed"],"today_failed":counts["failed"],
        "today_outcomes":QUOTA.audit_counts(recent),
        "today_task_counts":dict(tasks),
        "recent_checked":len(latest),"recent_failures":failure_recent,
        "latest_model":next((x["model"] for x in recent if x.get("model")),None),
        "latest_mode":next((x["provider_mode"] for x in recent if x.get("provider_mode")),None),
        "avg_duration_seconds":round(sum(duration)/len(duration),1) if duration else None,
        "background_classification_allowed":allowed,
        "background_soft_cap":None,"daily_provider_call_limit":None,
        "background_gate_reason":reason,
        "prospect_outcome_attribution":outcomes,
        "observed_token_input":None,"observed_token_output":None,
        "observed_cost_usd":None,
        "cost_data_available":False,
        "cost_note":"Provider审计尚未保存真实token和账单费用，不能估算或声称准确成本",
        "other_customer_facing_tasks_unchanged":True,
    }
