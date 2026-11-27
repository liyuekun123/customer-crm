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

import os
import sqlite_connection_policy as SQLITE
import account_limit_config as CONFIG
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
    active_only = " AND review_held_at IS NULL" if table == "email_outbox" else ""
    if owner_user_id:
        alias="e"
        if table=="email_outbox":
            owner_sql="COALESCE(NULLIF(e.sales_owner_user_id,''),c.owner_user_id)=?"
        else:
            owner_sql="c.owner_user_id=?"
        return int(conn.execute(
            f"""SELECT COUNT(*) FROM {table} e
                JOIN customers c ON c.id=e.customer_id
                WHERE e.approval_status='awaiting_approval'
                  AND e.status NOT IN ('sent','cancelled')
                  {('AND e.review_held_at IS NULL' if table=='email_outbox' else '')}
                  AND {owner_sql}""",(owner_user_id,)).fetchone()[0])
    return int(conn.execute(
        f"""SELECT COUNT(*) FROM {table}
            WHERE approval_status='awaiting_approval'
              AND status NOT IN ('sent','cancelled'){active_only}"""
    ).fetchone()[0])


def pending_usage(conn):
    """One live aggregate per channel; preserve global/orphan and owner counts.

    Request/transaction-local only. Do not persist this object or reuse it
    across mutations, admissions, databases, or processes.
    """
    total={"email":0,"whatsapp":0}
    owners={}
    for channel,table,owner_sql in (
        ("email","email_outbox","COALESCE(NULLIF(e.sales_owner_user_id,''),c.owner_user_id)"),
        ("whatsapp","whatsapp_outbox","c.owner_user_id")):
        held=" AND e.review_held_at IS NULL" if channel=="email" else ""
        for cid,owner,n in conn.execute(
            f"""SELECT CASE WHEN c.id IS NULL THEN 0 ELSE 1 END,
                       {owner_sql},COUNT(*)
                FROM {table} e LEFT JOIN customers c ON c.id=e.customer_id
                WHERE e.approval_status='awaiting_approval'
                  AND e.status NOT IN ('sent','cancelled'){held}
                GROUP BY 1,2"""):
            total[channel]+=n
            if cid and owner:
                owners.setdefault(owner,{"email":0,"whatsapp":0})[channel]+=n
    return {"company":total,"owners":owners}


def _single_snapshot(conn, *, owner_user_id: str | None = None, configured=False,
                     usage=None, config=None) -> dict[str, Any]:
    if usage is None:
        email = _count(conn, "email_outbox",owner_user_id=owner_user_id)
        whatsapp = _count(conn, "whatsapp_outbox",owner_user_id=owner_user_id)
    else:
        counts=usage["owners"].get(owner_user_id,{}) if owner_user_id else usage["company"]
        email,whatsapp=counts.get("email",0),counts.get("whatsapp",0)
    total = email + whatsapp
    caps={**(config["defaults"] if config is not None else CONFIG.limits(conn,owner_user_id)),"total":None} if configured else {"total":TOTAL_CAP,"email":EMAIL_CAP,"whatsapp":WHATSAPP_CAP}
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


def snapshot(conn, *, owner_user_id=None):
    with SQLITE.read_snapshot(conn):
        return _snapshot(conn,owner_user_id=owner_user_id)


def _snapshot(conn, *, owner_user_id=None):
    if not CONFIG.enabled(conn):
        return _single_snapshot(conn,owner_user_id=owner_user_id)
    config=CONFIG.read(conn)
    keys=("email","whatsapp")
    modes={k:config["modes"][k] for k in keys}
    caps={k:config["defaults"][k] for k in keys}
    usage=pending_usage(conn)
    shared=_single_snapshot(conn,configured=True,usage=usage,config=config)
    global_counts=shared["counts"]
    global_remaining={k:max(0,caps[k]-global_counts[k]) for k in keys}
    company_caps={**{k:caps[k] if modes[k]=="company" else None for k in keys},"total":None}
    any_personal=any(v=="per_account" for v in modes.values())
    def owner_snapshot(uid):
        local=_single_snapshot(conn,owner_user_id=uid,configured=True,usage=usage,config=config)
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
    rows=[owner_snapshot(x["id"]) for x in CONFIG.accounts(conn)]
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


def check(conn, channel: str, *, acquire_write_lock: bool = False,
          owner_user_id: str | None = None, customer_id: str | None = None) -> dict[str, Any]:
    channel = str(channel or "").strip().lower()
    if channel not in {"email", "whatsapp"}:
        raise ValueError("approval budget channel must be email or whatsapp")
    # A last-moment automatic draft check may acquire SQLite's write lock so
    # count + insert happen inside one writer transaction.  If the caller
    # already has a transaction, it already owns/participates in that boundary.
    if acquire_write_lock and not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    configured=CONFIG.enabled(conn)
    unresolved=False
    if customer_id is not None:
        actual=owner_for(conn,customer_id)
        if configured and (not CONFIG.active_owner(conn,actual) or (owner_user_id and actual!=owner_user_id)):
            unresolved=True
        if configured:owner_user_id=actual
    if configured and owner_user_id and not CONFIG.active_owner(conn,owner_user_id):unresolved=True
    out = snapshot(conn,owner_user_id=owner_user_id)
    reasons = ["approval_owner_unassigned_or_changed"] if unresolved else []
    if out["caps"]["total"] is not None and out["at_cap"]["total"]:
        reasons.append("total_pending_approval_cap")
    if out["at_cap"][channel]:
        reasons.append(f"{channel}_pending_approval_cap")
    out.update({
        "channel": channel,
        "allowed": not bool(reasons),
        "block_reason": reasons[0] if reasons else None,
        "block_reasons": reasons,
        "automatic_draft_only": True,
    })
    return out


def require_slot(conn, channel: str, *, customer_id=None, owner_user_id=None) -> dict[str, Any]:
    out = check(conn, channel, acquire_write_lock=True,customer_id=customer_id,owner_user_id=owner_user_id)
    if not out["allowed"]:
        raise ApprovalBudgetExceeded(channel, out)
    return out
