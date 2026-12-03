"""System-wide pending-approval budget for automatic draft creation.

This protects the user from an ever-growing approval backlog.  It applies only
where automatic workers explicitly opt in; manual UI draft actions may bypass it.

Caps:
- total pending approvals: 15
- email pending approvals: 10
- WhatsApp pending approvals: 8

All values are environment-configurable.
"""
from __future__ import annotations

import math
import os
import database_access as DB_ACCESS
import account_limit_config as CONFIG
from approval_repository import SQLiteApprovalRepository
from typing import Any

TOTAL_CAP = max(1, int(os.getenv("CRM_TOTAL_PENDING_APPROVAL_CAP", "15")))
EMAIL_CAP = max(1, int(os.getenv("CRM_EMAIL_PENDING_APPROVAL_CAP", "10")))
WHATSAPP_CAP = max(1, int(os.getenv("CRM_WHATSAPP_PENDING_APPROVAL_CAP", "8")))
VERSION = "approval-budget-v1"


class ApprovalBudgetExceeded(RuntimeError):
    def __init__(self, channel: str, result: dict[str, Any]):
        self.channel = channel
        self.result = result
        super().__init__(str(result.get("block_reason") or "approval_cap_reached"))


def _count(conn, table: str, *, owner_user_id: str | None = None) -> int:
    return DB_ACCESS.pending_approval_count(conn,table,owner_user_id=owner_user_id)

def pending_usage(conn,*,repository=None):
    """One live aggregate per channel; preserve global/orphan and owner counts.

    Request/transaction-local only. Do not persist this object or reuse it
    across mutations, admissions, databases, or processes.
    """
    store=repository or SQLiteApprovalRepository(conn)
    total={"email":0,"whatsapp":0}
    owners={}
    for channel in ("email","whatsapp"):
        for cid,owner,n in store.groups(channel):
            total[channel]+=n
            if cid and owner:
                owners.setdefault(owner,{"email":0,"whatsapp":0})[channel]+=n
    return {"company":total,"owners":owners}


def _single_snapshot(conn, *, owner_user_id: str | None = None, configured=False,
                     usage=None, config=None, repository=None) -> dict[str, Any]:
    store=repository or SQLiteApprovalRepository(conn)
    if usage is None:
        email = store.count("email_outbox",owner_user_id)
        whatsapp = store.count("whatsapp_outbox",owner_user_id)
    else:
        counts=usage["owners"].get(owner_user_id,{}) if owner_user_id else usage["company"]
        email,whatsapp=counts.get("email",0),counts.get("whatsapp",0)
    total = email + whatsapp
    caps={**(config["defaults"] if config is not None else store.limits(owner_user_id)),"total":None} if configured else {"total":TOTAL_CAP,"email":EMAIL_CAP,"whatsapp":WHATSAPP_CAP}
    remaining_email=max(0,caps["email"]-email)
    remaining_whatsapp=max(0,caps["whatsapp"]-whatsapp)
    remaining_total=(remaining_email+remaining_whatsapp if caps["total"] is None else max(0,caps["total"]-total))
    return {
        "version": VERSION,
        "scope":("owner" if owner_user_id else "company"),
        "owner_user_id":owner_user_id,
        "company_cap_enabled":not bool(owner_user_id),
        "counts": {
            "total": total,
            "email": email,
            "whatsapp": whatsapp,
        },
        "caps": {
            "total": caps["total"],
            "email": caps["email"],
            "whatsapp": caps["whatsapp"],
        },
        "remaining": {
            "total": remaining_total,
            "email": max(0, caps["email"] - email),
            "whatsapp": max(0, caps["whatsapp"] - whatsapp),
        },
        "at_cap": {
            "total": remaining_total<=0,
            "email": email >= caps["email"],
            "whatsapp": whatsapp >= caps["whatsapp"],
        },
    }


def snapshot(conn, *, owner_user_id=None, repository=None):
    store=repository or SQLiteApprovalRepository(conn)
    with store.snapshot():
        return _snapshot(conn,owner_user_id=owner_user_id,repository=store)


def _snapshot(conn, *, owner_user_id=None,repository=None):
    store=repository or SQLiteApprovalRepository(conn)
    if not store.configured():
        return _single_snapshot(conn,owner_user_id=owner_user_id,repository=store)
    config=store.config()
    keys=("email","whatsapp")
    modes={k:config["modes"][k] for k in keys}
    caps={k:config["defaults"][k] for k in keys}
    usage=pending_usage(conn,repository=store)
    shared=_single_snapshot(conn,configured=True,usage=usage,config=config,repository=store)
    global_counts=shared["counts"]
    global_remaining={k:max(0,caps[k]-global_counts[k]) for k in keys}
    company_caps={**{k:caps[k] if modes[k]=="company" else None for k in keys},"total":None}
    any_personal=any(v=="per_account" for v in modes.values())
    def owner_snapshot(uid):
        local=_single_snapshot(conn,owner_user_id=uid,configured=True,usage=usage,config=config,repository=store)
        own_counts=local["counts"]
        used={k:own_counts[k] if modes[k]=="per_account" else global_counts[k] for k in keys}
        rem={k:max(0,caps[k]-used[k]) for k in keys}
        rem["total"]=sum(rem.values())
        return {**local,"scope":"owner","counts":{**used,"total":own_counts["total"]},
                "owner_counts":own_counts,"caps":{**caps,"total":None},
                "remaining":rem,"at_cap":{k:rem[k]<=0 for k in rem},
                "modes":modes,"company_caps":company_caps,"total_limit_enabled":False,
                "company_cap_enabled":any(v is not None for v in company_caps.values())}
    if not any_personal:
        return {**shared,"modes":modes,"company_caps":company_caps,"total_limit_enabled":False,
                "company_cap_enabled":True}
    if owner_user_id:return owner_snapshot(owner_user_id)
    rows=[owner_snapshot(x["id"]) for x in store.accounts()]
    counts={k:sum(x["owner_counts"][k] for x in rows) for k in (*keys,"total")}
    aggregate_capacity={k:(caps[k]*len(rows) if modes[k]=="per_account" else caps[k]) for k in keys}
    aggregate_capacity["total"]=sum(aggregate_capacity.values())
    remaining=aggregate_remaining(rows,modes,global_remaining)
    return {"version":"approval-budget-v4","scope":"accounts_aggregate","owner_user_id":None,
        "counts":{**{k:global_counts[k] if modes[k]=="company" else counts[k] for k in keys},"total":global_counts["total"]},
        "caps":company_caps,"remaining":remaining,"modes":modes,
        "company_caps":company_caps,"company_remaining":{k:global_remaining[k] for k in keys if modes[k]=="company"},
        "total_limit_enabled":False,"company_cap_enabled":any(v is not None for v in company_caps.values()),
        "aggregate_capacity":aggregate_capacity,"account_limits":config["defaults"],
        "at_cap":{k:remaining[k]<=0 for k in remaining},"accounts":rows,
        "unassigned_or_inactive_counts":{k:global_counts[k]-counts[k] for k in counts}}


def aggregate_remaining(rows,modes,company_remaining,reserves=None):
    """Independent channel capacity. Total is a derived statistic, not a gate."""
    reserves=reserves or {}
    keys=("email","whatsapp")
    if "total" not in modes:
        out={}
        for k in keys:
            reserve=int(reserves.get(k,0))
            out[k]=sum(max(0,x["remaining"][k]-reserve) for x in rows)
            if modes[k]=="company":out[k]=min(out[k],max(0,company_remaining.get(k,0)-reserve))
        out["total"]=sum(out.values())
        return out
    # Compatibility for historical non-configured planning snapshots.
    keys=("total","email","whatsapp")
    slots=[{k:max(0,x["remaining"][k]-int(reserves.get(k,0))) for k in keys} for x in rows]
    shared={k:max(0,company_remaining.get(k,0)-int(reserves.get(k,0))) for k in keys if modes[k]=="company"}
    total=sum(x["total"] for x in slots)
    if "total" in shared:total=min(total,shared["total"])
    out={"total":total}
    for k in ("email","whatsapp"):
        n=min(total,sum(min(x[k],x["total"]) for x in slots))
        if k in shared:n=min(n,shared[k])
        out[k]=n
    return out


def owner_for(conn,cid):
    return CONFIG.owner_for_customer(conn,cid) if cid else None


def hot_lead_reserve_block(conn, out: dict[str, Any], channel: str,
                           customer_id: str | None) -> dict[str, Any] | None:
    """Keep the last slots of the unchanged email cap for hot leads.

    Daily outreach plan (owner-approved 2026-12-03): replies / RFQ / quote /
    sample customers must never be starved by cold work. Only active when the
    planner runs in ``on`` mode; any evaluation error fails open to the
    previous behaviour (cap only), never to an extra block.
    """
    if channel != "email" or not customer_id:
        return None
    try:
        import daily_outreach_planner as PLANNER
        if PLANNER.mode() != "on":
            return None
        cap = (out.get("caps") or {}).get("email")
        remaining = (out.get("remaining") or {}).get("email")
        if cap is None or remaining is None:
            return None
        ratio = min(0.8, max(0.0, float(os.getenv("CRM_HOT_LEAD_RESERVE_RATIO", "0.3"))))
        reserve = int(math.ceil(int(cap) * ratio))
        if reserve <= 0 or int(remaining) > reserve:
            return None
        import outreach_priority_service as SCORE
        now = PLANNER._now()
        row = conn.execute(
            "SELECT id,status,last_touch_at FROM customers WHERE id=?", (customer_id,)).fetchone()
        if not row:
            return None
        customer = {"id": row[0], "status": row[1], "last_touch_at": row[2]}
        signals = SCORE.load_signals(conn, [customer_id], now=now).get(customer_id, {})
        if SCORE.is_hot(customer, signals, now=now):
            return None
        return {"reserve": reserve, "remaining": int(remaining), "ratio": ratio}
    except Exception:
        return None


def check(conn, channel: str, *, acquire_write_lock: bool = False,
          owner_user_id: str | None = None, customer_id: str | None = None, repository=None) -> dict[str, Any]:
    channel = str(channel or "").strip().lower()
    if channel not in {"email", "whatsapp"}:
        raise ValueError("approval budget channel must be email or whatsapp")
    # A last-moment automatic draft check may acquire SQLite's write lock so
    # count + insert happen inside one writer transaction.  If the caller
    # already has a transaction, it already owns/participates in that boundary.
    store=repository or SQLiteApprovalRepository(conn)
    if acquire_write_lock:
        store.lock()
    configured=store.configured()
    unresolved=False
    if customer_id is not None:
        actual=store.owner(customer_id)
        if configured and (not store.active_owner(actual) or (owner_user_id and actual!=owner_user_id)):
            unresolved=True
        if configured:owner_user_id=actual
    if configured and owner_user_id and not store.active_owner(owner_user_id):unresolved=True
    out = snapshot(conn,owner_user_id=owner_user_id,repository=store)
    reasons = ["approval_owner_unassigned_or_changed"] if unresolved else []
    if out["caps"]["total"] is not None and out["at_cap"]["total"]:
        reasons.append("total_pending_approval_cap")
    if out["at_cap"][channel]:
        reasons.append(f"{channel}_pending_approval_cap")
    elif not reasons:
        reserve = hot_lead_reserve_block(conn, out, channel, customer_id)
        if reserve:
            reasons.append("hot_lead_reserve")
            out["hot_lead_reserve"] = reserve
    out.update({
        "channel": channel,
        "allowed": not bool(reasons),
        "block_reason": reasons[0] if reasons else None,
        "block_reasons": reasons,
        "automatic_draft_only": True,
    })
    return out


def require_slot(conn, channel: str, *, customer_id=None, owner_user_id=None, repository=None) -> dict[str, Any]:
    out = check(conn, channel, acquire_write_lock=True,customer_id=customer_id,owner_user_id=owner_user_id,repository=repository)
    if not out["allowed"]:
        raise ApprovalBudgetExceeded(channel, out)
    return out
