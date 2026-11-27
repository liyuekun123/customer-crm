"""Durable research scheduling, no new DB schema or business authority."""
from __future__ import annotations
import contextlib,datetime as dt,fcntl,os
from db import now_str

def table(conn,name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())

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

def manual_requests(conn,now):
    """Return owner-scoped explicit requests, FIFO, within bounded research window."""
    sources=[]
    if table(conn,"lanjing_manual_info_followup_requests"):
        sources.extend(dict(r) for r in conn.execute("""SELECT r.customer_id,r.requested_at,2 AS call_limit
          FROM lanjing_manual_info_followup_requests r JOIN customers c ON c.id=r.customer_id
          WHERE r.mode IN ('parallel','pause') AND r.state IN ('research','verifying','drafted_partial')
          AND r.deadline_date>=substr(?,1,10) AND c.owner_user_id=r.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''""",(now,)))
    if table(conn,"crm_manual_buyer_research"):
        sources.extend(dict(r) for r in conn.execute("""SELECT m.customer_id,m.last_requested_at AS requested_at,
          m.research_call_limit AS call_limit FROM crm_manual_buyer_research m JOIN customers c ON c.id=m.customer_id
          JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE m.state='research' AND c.owner_user_id=m.requested_by
          AND coalesce(c.excluded,0)=0 AND coalesce(c.merged_into,'')='' AND coalesce(c.domain,'')<>''
          AND NOT (r.status IN ('done','done_no_buyer','superseded') AND r.attempt_count>m.previous_research_attempts)"""))
    import provider_efficiency_guard as E
    from lanjing_procurement_contact_research_service import NO_NEW_PROVIDER_EXECUTION_SOURCES
    calls=E.audit_rows(conn,since=min((x["requested_at"] for x in sources),default=now),task_name="discover_procurement_contacts_v1") if sources else []
    unique={}
    for x in sorted(sources,key=lambda x:(x["requested_at"],x["customer_id"])):
        actual=sum(r["customer_id"]==x["customer_id"] and r["started_at"]>=x["requested_at"]
            and r["receipt_source"] not in NO_NEW_PROVIDER_EXECUTION_SOURCES
            and r["status"] not in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait") for r in calls)
        if actual<int(x["call_limit"] or 2):unique.setdefault(x["customer_id"],x)
    return unique

def next_manual(conn,now):
    from temporary_delivery_policy import research_paused
    for cid in manual_requests(conn,now):
        if research_paused(conn,cid):continue
        row=conn.execute("""SELECT c.* FROM customers c JOIN crm_procurement_research r ON r.customer_id=c.id
          WHERE c.id=? AND r.status IN ('deferred','retry','done_no_buyer','identity_hold','done')
          AND (r.next_due_at IS NULL OR r.next_due_at<=?)
          AND (SELECT count(*) FROM provider_call_audit a WHERE a.customer_id=c.id
             AND a.task_name='discover_procurement_contacts_v1' AND substr(a.started_at,1,10)=substr(?,1,10))<2""",(cid,now,now)).fetchone()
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

def defer(conn,cid,now,reason,due):
    from lanjing_procurement_contact_research_service import VERSION
    conn.execute("""INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)
      VALUES(?,?,'deferred',0,?,?,?,?) ON CONFLICT(customer_id) DO UPDATE SET
      version=excluded.version,status='deferred',next_due_at=excluded.next_due_at,last_error=excluded.last_error,updated_at=excluded.updated_at""",
      (cid,VERSION,due,reason,now,now))

def recover_interrupted(conn,now=None):
    """Caller owns global research worker lock; no live worker can be reclaimed.
    Keep attempts and provider audits intact. Any actual/ambiguous paid attempt
    waits at least until next day; never replay an ambiguous provider receipt."""
    import lanjing_procurement_contact_research_service as P
    import provider_efficiency_guard as E
    import services as A
    now=now or now_str()
    if not table(conn,"crm_procurement_research"):return []
    rows=conn.execute("""SELECT r.*,c.owner_user_id FROM crm_procurement_research r JOIN customers c ON c.id=r.customer_id WHERE r.status='running'""").fetchall()
    recovered=[]
    for r in rows:
        calls=E.audit_rows(conn,since=r["updated_at"],task_name="discover_procurement_contacts_v1")
        paid=any(x["customer_id"]==r["customer_id"] and x["receipt_source"] not in P.NO_NEW_PROVIDER_EXECUTION_SOURCES
          and x["status"] not in ("quota_exhausted","quota_paused","deduplicated_no_call","provider_quota_wait") for x in calls)
        completed=next((x for x in calls if x.get("customer_id")==r["customer_id"] and x.get("status")=="completed" and x.get("receipt_id")),None)
        if completed:
            conn.execute("""UPDATE crm_procurement_research SET status='result_review',next_due_at=NULL,
                last_error=?,updated_at=? WHERE customer_id=? AND status='running'""",
                ("completed_receipt_requires_review:"+str(completed["receipt_id"])[:80],now,r["customer_id"]))
            A.log_change(conn,"customers",r["customer_id"],"procurement_research_recovery","running","result_review",
                         actor="procurement_scheduler",reason="completed provider receipt retained; no automatic repurchase")
            recovered.append({"customer_id":r["customer_id"],"reason":"completed_receipt_requires_review","next_due_at":None})
            continue
        b=P._provider_research_budget(conn,now,owner_user_id=r["owner_user_id"])
        reason="interrupted_provider_outcome_wait" if paid else "daily_budget_exhausted" if not b["eligible"] else "interrupted_requeued"
        due=next_day(now) if paid or not b["eligible"] else now
        defer(conn,r["customer_id"],now,reason,due)
        A.log_change(conn,"customers",r["customer_id"],"procurement_research_recovery","running","deferred",
                     actor="procurement_scheduler",reason=reason+"; next_due_at="+due+"; existing provider audits retained")
        recovered.append({"customer_id":r["customer_id"],"reason":reason,"next_due_at":due})
    return recovered

def worker_snapshot(conn,customer_id,worker,now=None):
    """Read-only presentation: next eligibility, not a guaranteed start time."""
    from lanjing_procurement_contact_research_service import _provider_research_budget
    now=now or now_str();w=dict(worker or {})
    c=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not c:return w
    b=_provider_research_budget(conn,now,owner_user_id=c[0])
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
