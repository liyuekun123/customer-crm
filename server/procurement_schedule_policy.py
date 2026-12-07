"""Durable research scheduling, no new DB schema or business authority."""
from __future__ import annotations
import contextlib,datetime as dt,fcntl,os
from db import now_str

def table(conn,name,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return bool(repo.row("post_link_table",name))

@contextlib.contextmanager
def worker_lock(conn):
    path=next((r[2] for r in conn.execute("PRAGMA database_list") if r[1]=="main"),"")
    if not path:
        yield True
        return
    fd=os.open(path+".procurement-worker.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:os.close(fd)

def next_day(now):
    return (dt.date.fromisoformat(str(now)[:10])+dt.timedelta(days=1)).isoformat()+" 00:00:00"

def manual_requests(conn,now,*,repository=None):
    """Return owner-scoped explicit requests, FIFO, within bounded research window."""
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    sources=[]
    if table(conn,"lanjing_manual_info_followup_requests",repository=repo):
        sources.extend(dict(r) for r in repo.rows("schedule_parallel",now))
    if table(conn,"crm_manual_buyer_research",repository=repo):
        sources.extend(dict(r) for r in repo.rows("schedule_manual"))
    import provider_efficiency_guard as E
    from lanjing_procurement_contact_research_service import NO_NEW_PROVIDER_EXECUTION_SOURCES
    calls=E.audit_rows(conn,since=min((x["requested_at"] for x in sources),default=now),task_name="discover_procurement_contacts_v1",repository=repo) if sources else []
    unique={}
    for x in sorted(sources,key=lambda x:(x["requested_at"],x["customer_id"])):
        actual=sum(r["customer_id"]==x["customer_id"] and r["started_at"]>=x["requested_at"]
            and r["receipt_source"] not in NO_NEW_PROVIDER_EXECUTION_SOURCES
            and r["status"] not in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait") for r in calls)
        if actual<int(x["call_limit"] or 2):unique.setdefault(x["customer_id"],x)
    return unique

def next_manual(conn,now,*,repository=None):
    from temporary_delivery_policy import research_paused
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    for cid in manual_requests(conn,now,repository=repo):
        if research_paused(conn,cid,repository=repo):continue
        row=repo.row("schedule_next_manual",cid,now,now)
        if row:return row
    return None

def reserve_budget(budget,manual):
    b=dict(budget)
    cap=int(b["max_new_provider_calls"]);used=int(b["new_or_uncertain_calls"])
    # One shared configured cap. Explicit manual requests retain scheduling
    # priority via next_manual; no hidden reservation deprives automation.
    b["manual_reserved"]=0;b["automatic_limit"]=cap
    if used>=cap:b.update(eligible=False,reason="daily_budget_exhausted")
    elif not b["eligible"]:b["reason"]="research_owner_unavailable"
    return b

def defer(conn,cid,now,reason,due,*,repository=None):
    from lanjing_procurement_contact_research_service import VERSION
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    repo._lookup("schedule_defer",cid,VERSION,due,reason,now,now)

def recover_interrupted(conn,now=None,*,repository=None,budget_for_owner=None):
    """Caller owns global research worker lock; no live worker can be reclaimed.
    Keep attempts and provider audits intact. Any actual/ambiguous paid attempt
    waits at least until next day; never replay an ambiguous provider receipt."""
    import lanjing_procurement_contact_research_service as P
    import provider_efficiency_guard as E
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if repo.conn is not conn:raise ValueError("Recovery repository connection mismatch")
    now=now or now_str()
    if repo.index and not getattr(conn,"_is_pg_compat",False):
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        if budget_for_owner is None:
            raise RuntimeError("PostgreSQL recovery requires the worker budget contract")
    budget_for_owner=budget_for_owner or (lambda owner:P._provider_research_budget(conn,now,owner_user_id=owner))
    if not table(conn,"crm_procurement_research",repository=repo):return []
    rows=repo.rows("schedule_interrupted")
    recovered=[]
    for r in rows:
        calls=E.audit_rows(conn,since=r["updated_at"],task_name="discover_procurement_contacts_v1",repository=repo)
        decision=_interrupted_decision(r,calls,now,budget=lambda:budget_for_owner(r["owner_user_id"]))
        recovered.append(_persist_interrupted(conn,r,decision,now,repository=repo))
    return recovered


def _interrupted_decision(r,calls,now,*,budget):
    import lanjing_procurement_contact_research_service as P
    paid=any(x["customer_id"]==r["customer_id"] and x["receipt_source"] not in P.NO_NEW_PROVIDER_EXECUTION_SOURCES
      and x["status"] not in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait") for x in calls)
    completed=next((x for x in calls if x.get("customer_id")==r["customer_id"] and x.get("status")=="completed" and x.get("receipt_id")),None)
    if completed:
        # Completed receipt already exists on disk; re-queue immediately so the
        # next worker tick replays the cached receipt without re-billing the provider.
        return "completed_receipt_replay",now,None
    b=budget()
    reason="interrupted_provider_outcome_wait" if paid else "daily_budget_exhausted" if not b["eligible"] else "interrupted_requeued"
    due=next_day(now) if paid or not b["eligible"] else now
    return reason,due,None


def _persist_interrupted(conn,r,decision,now,*,repository):
    """Original recovery write segment, caller owns exclusive Worker lock.

    The shared SQL is not an independent PG recovery entry point.
    """
    import services as A
    if repository.conn is not conn:raise ValueError("Recovery repository connection mismatch")
    reason,due,receipt=decision
    if receipt is not None:
        repository._lookup("schedule_review_receipt","completed_receipt_requires_review:"+receipt,now,r["customer_id"])
        A.log_change(conn,"customers",r["customer_id"],"procurement_research_recovery","running","result_review",
                     actor="procurement_scheduler",reason="completed provider receipt retained; no automatic repurchase",write_row=repository.audit_row)
    else:
        defer(conn,r["customer_id"],now,reason,due,repository=repository)
        A.log_change(conn,"customers",r["customer_id"],"procurement_research_recovery","running","deferred",
                     actor="procurement_scheduler",reason=reason+"; next_due_at="+due+"; existing provider audits retained",write_row=repository.audit_row)
    return {"customer_id":r["customer_id"],"reason":reason,"next_due_at":due}

def worker_snapshot(conn,customer_id,worker,now=None,*,owner_user_id=None,budget_cache=None):
    """Read-only presentation: next eligibility, not a guaranteed start time."""
    from lanjing_procurement_contact_research_service import _provider_research_budget
    now=now or now_str();w=dict(worker or {})
    owner=owner_user_id
    if not owner:
        c=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone()
        if not c:return w
        owner=c[0]
    cache_key=(str(owner),str(now)[:10])
    if isinstance(budget_cache,dict) and cache_key in budget_cache:
        b=budget_cache[cache_key]
    else:
        b=_provider_research_budget(conn,now,owner_user_id=owner)
        if isinstance(budget_cache,dict):
            budget_cache[cache_key]=b
    w["budget_used"]=b["new_or_uncertain_calls"];w["budget_limit"]=b["max_new_provider_calls"]
    if w.get("status")=="running":
        w["display_status"]="running"
        w["next_due_at"]=None
    elif not b["eligible"] and w.get("status") in (None,"retry","deferred","identity_hold","done_no_buyer"):
        w["display_status"]="budget_wait" if b["new_or_uncertain_calls"]>=b["max_new_provider_calls"] else "owner_wait"
        w["next_due_at"]=max(w.get("next_due_at") or "",next_day(now)) if w["display_status"]=="budget_wait" else None
    elif w.get("status") in ("retry","deferred") and (w.get("next_due_at") or "")<=now:
        w["display_status"]="queued"
        w["next_due_at"]=now
    else:w["display_status"]=w.get("status") or "queued"
    # Provider-wide circuit is independent of the owner's daily count.
    if w["display_status"] not in ("running","budget_wait","owner_wait","done"):
        import email_ai_provider as AIP
        state=AIP.quota_wait_state("discover_procurement_contacts_v1")
        if state:
            w["display_status"]="provider_wait"
            probe=state.get("probe_after")
            if probe:
                try:
                    parsed=dt.datetime.fromisoformat(probe)
                    if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
                    probe=parsed.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
                    w["next_due_at"]=max(w.get("next_due_at") or "",probe)
                except (TypeError,ValueError):w["next_due_at"]=None
            else:w["next_due_at"]=None
    return w
