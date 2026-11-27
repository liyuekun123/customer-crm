"""Read-only cross-worker priority and replenishment planner for Lanjing."""
from __future__ import annotations
import datetime as dt
from collections import Counter

VERSION="lanjing-actionable-dispatch-v1"
RETAINED={"lanjing_existing_contact_replacement",
          "lanjing_existing_product_application_research"}
HUMAN={"needs_human","awaiting_email_approval","awaiting_approval",
       "awaiting_scheduled_send","delivery_unconfirmed"}
PAUSED={"research_paused_no_new_evidence","loop_frozen","paused","bounce_invalidated"}
SUPPRESSED={"暂停","停止联系","不再开发","排除","禁联"}
GENERAL={"no_reply_followup","waiting_reply","reply_review","bounce_recovery",
         "contact_research","internal_review","low_frequency_review"}

def _time(value):
    if value is None:return None
    try:return dt.datetime.fromisoformat(str(value).strip()[:19])
    except (TypeError,ValueError):return None

def _lane(kind):
    if kind.startswith("opportunity_"):return "P0"
    if kind in ("no_reply_followup","waiting_reply","lanjing_development_followup",
                "reply_review","bounce_recovery"):return "P1"
    if kind in RETAINED or kind=="lanjing_development_activate":return "P2"
    if kind=="first_touch":return "P3"
    return "P4"

def _classify(t,now):
    kind=str(t["task_type"] or "")
    state=str(t["processing_state"] or "")
    if t["excluded"] or t["merged_into"] or t["customer_status"] in SUPPRESSED:
        return "blocked","customer_restricted_or_excluded"
    if state in PAUSED:return "blocked","paused_without_new_evidence"
    if state in HUMAN:return "needs_human",state
    if kind=="first_touch":return "needs_human","first_touch_specialist_only"
    if kind in RETAINED and state not in ("research_due","research_retry"):
        return "blocked","retained_research_not_ready"
    if kind=="lanjing_development_activate" and state not in (
            "contact_preflight","needs_contact_replacement"):
        return "blocked","activation_preflight_not_ready"
    if kind=="lanjing_pool_research" and state not in ("pool_due","pool_retry","research_due"):
        return "blocked","prospect_cooldown"
    due=_time(t["due_date"])
    retry=_time(t["next_worker_at"])
    if due and due>now:return "future","not_due"
    if retry and retry>now:return "future","worker_cooldown"
    if kind.startswith("opportunity_"):
        return "needs_human","commercial_internal_action"
    if kind in RETAINED:return "ready_now","due_evidence_work"
    return "candidate","specialist_preflight_required"

def plan(conn,*,now=None,limit=25,approval_remaining=None,general_queue=None):
    """Read-only ranking, not permission to contact or spend Provider tokens."""
    now=now or dt.datetime.now()
    if general_queue is None:
        # A generic contact_research task may actually require a person.
        # Its owning Task Work classifier is authoritative for execution.
        import task_work_service as GENERAL_WORKER
        general_queue=GENERAL_WORKER.queue_snapshot(conn=conn,limit=1000,now=now)
    generic={x["id"]:x for x in (general_queue.get("items") or [])}
    counts=Counter();reasons=Counter();ready=[]
    rows=conn.execute("""SELECT t.id,t.customer_id,t.task_type,
             t.processing_state,t.priority,t.due_date,t.next_worker_at,
             t.attempt_index,c.name customer_name,c.status customer_status,
             c.excluded,c.merged_into FROM tasks t
             JOIN customers c ON c.id=t.customer_id
             WHERE t.status='open' ORDER BY t.id""")
    for raw in rows:
        t=dict(raw);state,reason=_classify(t,now)
        if str(t["task_type"] or "") in GENERAL and state in ("ready_now","candidate"):
            queue=(generic.get(t["id"]) or {}).get("queue")
            if queue not in ("auto_due","stale"):
                state=("future" if queue=="auto_future" else
                       "needs_human" if queue in ("needs_human","awaiting_approval") else
                       "blocked")
                reason="generic_worker_"+str(queue or "no_eligible_handler")
        counts[state]+=1;reasons[reason]+=1
        if state not in ("ready_now","candidate"):continue
        lane=_lane(str(t["task_type"] or ""))
        due=_time(t["due_date"])
        age=max(0,int((now-due).total_seconds()//3600)) if due else 0
        score={"P0":500,"P1":400,"P2":300,"P3":200,"P4":100}[lane]
        score+=25 if t["priority"]=="A" else 10 if t["priority"]=="B" else 0
        score+=min(age,48)-min(35,10*max(0,int(t["attempt_index"] or 0)))
        ready.append({"task_id":t["id"],"customer_id":t["customer_id"],
              "customer_name":t["customer_name"],"task_type":t["task_type"],
              "lane":lane,"state":state,"reason":reason,
              "due_date":t["due_date"],"score":score})
    ready.sort(key=lambda x:(-x["score"],x["due_date"] or "",x["task_id"]))
    import lanjing_verified_research_outreach_service as OFFICIAL
    funnel=OFFICIAL.preview_backfill(conn,limit=150)
    gateways=funnel["raw_verified_gateways"]
    eligible=funnel["eligible_for_worker_preflight"]
    copy_ready=funnel["draftable_after_rejection_cache"]
    pending_fit=funnel["requires_fit_review"]
    high=sum(x["lane"] in ("P0","P1","P2") for x in ready)
    slots=(approval_remaining is None or int(approval_remaining)>0)
    return {"ok":True,"version":VERSION,"read_only":True,
            "counts":dict(counts),"reasons":dict(reasons),
            "ready_count":len(ready),
            "priority_items":ready[:max(1,min(int(limit),100))],
            "backfill":{"verified_gateway_potential":int(gateways),
                "fully_preflight_eligible":int(eligible),
                "draftable_after_rejection_cache":int(copy_ready),
                "identical_copy_rejections_cached":int(
                    funnel["identical_copy_rejections_cached"]),
                "needs_first_party_buyer_fit_review":int(pending_fit),
                "preflight_reasons":funnel["reasons"],
                "suggested_lane":("P3_verified_gateway_preflight"
                                  if not high and copy_ready and slots else
                                  "P4_first_party_buyer_fit" if not high and
                                  pending_fit else
                                  "P4_evidence_supply" if not high else
                                  "P0_P2_existing_work"),
                "approval_capacity_available":slots,
                "work_authorized":False},
            "provider_calls":0,"messages_sent":False}


def allocate(snapshot, *, stage="before_workers"):
    """Conservative capacity routing, NEVER authority to send or spend.

    Bounded by the pre-existing 4-per-worker ceilings and current approval
    slots. The owning worker makes final legal/Provider/cooldown decisions.
    A stale high-priority task must be re-evaluated *after* its worker has
    advanced it, otherwise one blocked contact starves cold replenishment.
    """
    backfill=(snapshot or {}).get("backfill") or {}
    eligible=max(0,int(backfill.get(
        "draftable_after_rejection_cache",
        backfill.get("fully_preflight_eligible") or 0) or 0))
    fit_due=max(0,int(backfill.get("needs_first_party_buyer_fit_review") or 0))
    slots=(backfill.get("approval_capacity_available") is not False)
    high=any(x.get("lane") in ("P0","P1","P2")
             for x in (snapshot or {}).get("priority_items") or [])
    if stage=="before_workers":
        # Keep low but nonzero capacity for first-party qualification even
        # if all current candidates were already classified.
        return {"fit_limit":min(4,max(1,fit_due)),
                "promote_limit":2,
                "send_authorized":False,
                "provider_calls_authorized":False}
    # Recomputed after high-priority preflight/replacements. Do NOT count
    # raw email contacts as drafting supply or invoke a worker for zero.
    cold=min(4 if not high else 2,eligible,4)
    if not slots:cold=0
    return {"official_draft_limit":cold,
            "priority_pressure":high,
            "fully_preflight_eligible":eligible,
            "no_draft_reason":(
                "approval_capacity_exhausted" if not slots else
                "no_qualified_draft_candidates" if eligible==0 else None),
            "send_authorized":False,
            "provider_calls_authorized":False}
