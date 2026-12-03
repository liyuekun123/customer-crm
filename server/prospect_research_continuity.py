"""Read-only resource-event accounting and queue ranking. Only explicitly proven no-execution events are excluded; real and uncertain attempts retain the same daily hard cap."""
from __future__ import annotations

import datetime as dt
import account_limit_config as LIMIT
import json
from collections import Counter
from zoneinfo import ZoneInfo

VERSION = "prospect-research-continuity-v3"
TRIAGE_MAX_SHARE_DENOMINATOR = 4
TRIAGE_MAX_DAILY_EVENTS = 8


def triage_daily_cap(hard_cap: int) -> int:
    """Quarter of current research reservation budget, max eight events."""
    value = max(0, int(hard_cap))
    return min(TRIAGE_MAX_DAILY_EVENTS, value // TRIAGE_MAX_SHARE_DENOMINATOR)


def _json(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def quality_priority(item: dict) -> int:
    """Deterministic FIRST-PARTY quality tie-breaker, not an eligibility gate.

    Scoring never substitutes for normal state, qualification, cooldown,
    official channel, hold or send permissions.
    """
    state = str(item.get("state") or item.get("agent_state") or "")
    if state not in {"deep_research", "contacts"}:
        return 0
    attempts = int(item.get("contact_research_attempts") or 0)
    if attempts >= 2:
        return 0
    action = str(item.get("qg03_next_action") or "")
    score = (
        (26 if item.get("country_validation_status") == "confirmed" else 0)
        + (26 if item.get("buyer_fit") in {"target_buyer", "distributor_buyer"} else 0)
        + (12 if item.get("qg03_identity_verified") else 0)
        + (12 if attempts == 0 else 4)
        + min(2, max(0, int(item.get("qg03_official_pages") or 0))) * 14
    )
    if action == "find_official_contact":
        score += 22
    elif action == "verify_country":
        score += 8
    elif action == "verify_buyer_role":
        score += 4
    return score


def next_reset(*, day: str, timezone: str) -> str:
    """Next configured business-day midnight, including DST transitions."""
    zone = ZoneInfo(timezone)
    tomorrow = dt.date.fromisoformat(day) + dt.timedelta(days=1)
    return dt.datetime.combine(tomorrow, dt.time.min, zone).isoformat(timespec="seconds")


def budget_snapshot(conn, *, day: str, timezone: str, hard_cap: int,repository=None) -> dict:
    """Keep distinct outcome statistics separate from resource reservations.

    Real/uncertain attempts (including repeated attempts) remain chargeable.
    Only positively identified cache-only or preflight-skipped events are free.
    """
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    if repo.conn is not conn:raise ValueError("Prospect budget repository connection mismatch")
    if repo.index and not getattr(conn,"_is_pg_compat",False):
        from approval_repository import PostgresApprovalRepository
        store=PostgresApprovalRepository(conn)
        with store.snapshot():
            return _budget_snapshot(conn,day=day,timezone=timezone,hard_cap=hard_cap,
                repository=repo,configuration=_budget_config(conn,store=store))
    return _budget_snapshot(conn,day=day,timezone=timezone,hard_cap=hard_cap,
        repository=repo,configuration=_budget_config(conn))


def _budget_config(conn,*,store=None):
    if store is None:
        configured=LIMIT.enabled(conn)
        return (LIMIT.read(conn),[a["id"] for a in LIMIT.accounts(conn)]) if configured else (None,[])
    if store.conn is not conn:raise ValueError("Prospect configuration connection mismatch")
    with store.snapshot():
        return (store.config(),[a["id"] for a in store.accounts()]) if store.configured() else (None,[])


def _budget_snapshot(conn,*,day,timezone,hard_cap,repository,configuration):
    repo=repository
    config,owners=configuration
    start = (dt.date.fromisoformat(day)-dt.timedelta(days=1)).isoformat()+" 00:00:00"
    end = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat() + " 00:00:00"
    latest = {}
    events = Counter()
    by_action = Counter()
    waiting_reasons = Counter()
    verified_contact_events = 0
    triage_events = 0
    chargeable_events = 0
    no_call_events = Counter()
    productive_candidates = set()
    configured=config is not None
    if configured:
        scope=config["modes"]["prospect_daily"]
        hard_cap=config["defaults"]["prospect_daily"]
    else:
        scope="company"; owners=[]
    owner_usage=Counter()
    historic_estimates=0
    unallocated=0
    candidate_owner={}
    if configured:
        candidate_owner={r[0]:r[1] for r in repo.prospect_budget_owners()}

    for run in repo.prospect_budget_runs(start,end):
        for result in _json(run["result_json"]).get("results") or []:
            if not isinstance(result, dict):
                continue
            item = result.get("item") or {}
            if (item.get("research_budget_day") or str(run["started_at"])[:10])!=day:continue
            if run["actor"]!="daily_acquisition" and not item.get("research_budget_day"):continue
            cid = str(item.get("source_ref") or "")
            if not cid:
                continue
            # New mixed Agent batches can also contain unrelated email work.
            if item.get("state") not in ("contacts","deep_research","cached_channel_verification","review_triage",None) and not item.get("qg08_research_only"):
                continue
            if result.get("research_budget_blocked"):continue
            state = str(result.get("status") or "unknown")
            events[state] += 1
            action = str((result.get("research") or {}).get("action") or
                         (result.get("triage") or {}).get("action") or "none")
            by_action[action] += 1
            triage = result.get("triage") or {}
            reason = str(triage.get("outcome") or result.get("reason") or "unspecified")
            if state == "waiting":
                waiting_reasons[reason] += 1
            research = result.get("research") or {}
            # Exclude only positive no-execution evidence, not a repeated ID,
            # a failed lookup, waiting, or an unknown outcome. Cache-only
            # verification has no new website research or Provider call.
            cache_only=(action=="cached_company_contact_verified"
                        and research.get("website_requests")==0
                        and not research.get("created_outbox"))
            skipped=(result.get("inventory_skipped") is True
                     and state=="waiting" and not research and not triage)
            if cache_only:no_call_events["cache_only"]+=1
            elif skipped:no_call_events["inventory_preflight_skipped"]+=1
            else:
                chargeable_events+=1
                if str(item.get("state") or "")=="review_triage":triage_events+=1
                if configured:
                    owner=item.get("research_budget_owner")
                    if not owner and "research_budget_owner" not in item:
                        owner=candidate_owner.get(cid)
                        if not owner and owners:
                            owner=min(owners,key=lambda x:(owner_usage[x],x))
                        historic_estimates+=1
                    if owner:owner_usage[owner]+=1
                    else:
                        unallocated+=1
                        if owners:
                            estimated=min(owners,key=lambda x:(owner_usage[x],x))
                            owner_usage[estimated]+=1
            if state=="researched" and (
                research.get("accepted_contact_ids") or
                research.get("state_after") in ("recommended","gateway","category_review") or
                triage.get("state_after") in ("recommended","gateway","category_review")):
                productive_candidates.add(cid)
            if research.get("accepted_contact_ids"):
                verified_contact_events += 1
            # Preserve result order within same batch (later events win).
            latest[cid] = {
                "status": state,
                "action": action,
                "run": run["id"],
                "waiting_reason": reason if state == "waiting" else None,
            }
    result_states = Counter(x["status"] for x in latest.values())
    reserved = sum(
        1 for x in latest.values()
        if x["status"] != "error"
    )
    latest_wait_reasons = Counter(
        x["waiting_reason"] for x in latest.values()
        if x["status"] == "waiting"
    )
    # No company cap in personal mode; this is only a sum of usable slots.
    slots={uid:max(0,int(hard_cap)-owner_usage[uid]) for uid in owners}
    shared_remaining=max(0,int(hard_cap)-chargeable_events)
    remaining=(sum(slots.values()) if scope=="per_account" else shared_remaining)
    triage_cap = triage_daily_cap(int(hard_cap)*(len(owners) if scope=="per_account" else 1))
    # Distinct reservation/outcome statistics are retained for audit only.
    # The admission cap uses chargeable events, including uncertain/errors.
    return {
        "version": VERSION, "business_date": day, "timezone": timezone,
        "hard_cap": max(0, int(hard_cap)), "reserved_candidates": reserved,
        "remaining_slots":remaining,
        "configured_scope":scope,"configured_limit":int(hard_cap),
        "company_cap":int(hard_cap) if scope=="company" else None,
        "owner_usage":dict(owner_usage),"owner_remaining":slots,
        "historical_owner_estimates":historic_estimates,"unallocated_events":unallocated,
        "chargeable_research_events":chargeable_events,
        "proven_no_call_events":sum(no_call_events.values()),
        "no_call_event_reasons":dict(no_call_events),
        "productive_candidates_in_event_ledger":len(productive_candidates),
        "latest_completed_candidates": sum(
            result_states[s] for s in ("researched", "needs_human", "processed")
        ),
        "latest_waiting_candidates": result_states["waiting"],
        "latest_error_candidates": result_states["error"],
        "result_events": sum(events.values()),
        "repeated_selection_events": max(0, sum(events.values()) - len(latest)),
        "result_event_statuses": dict(events),
        "research_actions": dict(by_action),
        "cached_contact_verification_events":by_action["cached_company_contact_verified"],
        "non_cache_research_events":sum(events.values())-by_action["cached_company_contact_verified"],
        "cached_validation_is_not_new_buyer_or_promotion":True,
        "waiting_reason_events": dict(waiting_reasons),
        "latest_waiting_reasons": dict(latest_wait_reasons),
        "accepted_contact_result_events": verified_contact_events,
        "triage_event_spend": triage_events,
        "triage_daily_cap": triage_cap,
        "triage_remaining_slots": max(0, triage_cap - triage_events),
        "triage_does_not_borrow_from_reserved_high_quality_slots": True,
        "next_reset_at": next_reset(day=day, timezone=timezone),
        "cap_not_increased": True,
        "waiting_does_not_release_budget": True,
        "no_auto_promotion_or_outbound": True,
    }


RESEARCH_STATES={"contacts","deep_research","cached_channel_verification","review_triage"}


def research_item(item):
    return item.get("state") in RESEARCH_STATES or bool(item.get("qg08_research_only"))


def assign_budget_owner(conn,item,snap,*,repository=None):
    """Budget attribution only, never customer assignment or sending rights."""
    cid=item["source_ref"]
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    row=repo.prospect_budget_owner(cid)
    active=[a["id"] for a in LIMIT.accounts(conn,repository=repo)]
    if row and row[0]:
        return row[1] if row[1] in active else None
    if not active:return None
    if snap["configured_scope"]=="per_account":
        active=[u for u in active if snap["owner_remaining"].get(u,0)>0]
    if not active:return None
    return min(active,key=lambda u:(snap["owner_usage"].get(u,0),u))


def configured_snapshot(conn,day,timezone,hard_cap,productive_count=0,*,repository=None):
    snap=budget_snapshot(conn,day=day,timezone=timezone,hard_cap=hard_cap,repository=repository)
    unexplained=max(0,int(productive_count)-snap["productive_candidates_in_event_ledger"])
    snap["unexplained_controller_reservations"]=unexplained
    snap["budget_consumed"]=snap["chargeable_research_events"]+unexplained
    if snap["configured_scope"]=="per_account":
        # Historical controller-only entries lack candidate attribution.
        # Reserve them conservatively against the least-used active slots.
        for _ in range(unexplained):
            available=[u for u,n in snap["owner_remaining"].items() if n>0]
            if not available:break
            uid=min(available,key=lambda u:(snap["owner_usage"].get(u,0),u))
            snap["owner_usage"][uid]=snap["owner_usage"].get(uid,0)+1
            snap["owner_remaining"][uid]-=1
        snap["remaining_slots"]=sum(snap["owner_remaining"].values())
    else:snap["remaining_slots"]=max(0,snap["configured_limit"]-snap["budget_consumed"])
    return snap


def eligible_items(conn,items):
    if not LIMIT.enabled(conn):return items
    import daily_acquisition_service as DAS
    policy=DAS.get_policy(conn)
    day=DAS.business_date(timezone=policy["timezone"])
    metrics=DAS._funnel_metrics(conn,day,policy)
    snap=configured_snapshot(conn,day,policy["timezone"],policy["daily_research_hard_cap"],metrics["researched"])
    return [i for i in items if not research_item(i) or (
        snap["remaining_slots"]>0 and (snap["configured_scope"]=="company" or
        snap["owner_remaining"].get(assign_budget_owner(conn,i,snap),0)>0))]


def reserve(conn,run_id,item):
    """Atomically persist a chargeable pending event before any research.
    A crash/uncertain outcome cannot reset the day's usage.
    """
    if not LIMIT.enabled(conn) or not research_item(item):return item
    import daily_acquisition_service as DAS
    conn.execute("BEGIN IMMEDIATE")
    try:
        policy=DAS.get_policy(conn)
        day=DAS.business_date(timezone=policy["timezone"])
        metrics=DAS._funnel_metrics(conn,day,policy)
        snap=configured_snapshot(conn,day,policy["timezone"],policy["daily_research_hard_cap"],metrics["researched"])
        owner=assign_budget_owner(conn,item,snap)
        if snap["remaining_slots"]<=0 or (snap["configured_scope"]=="per_account" and
                (not owner or snap["owner_remaining"].get(owner,0)<=0)):
            conn.rollback()
            return None
        if item.get("state")=="review_triage" and snap["triage_remaining_slots"]<=0:
            conn.rollback()
            return None
        item={**item,"research_budget_owner":owner,"research_budget_day":day}
        _persist_reservation(conn,run_id,item)
        conn.commit()
        return item
    except Exception:
        conn.rollback();raise


def _persist_reservation(conn,run_id,item,*,repository=None):
    """Original ledger write after admission; caller owns transaction and quota lock."""
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    row=repo.prospect_reservation_payload(run_id)
    if not row:raise RuntimeError("research run is not active")
    payload=_json(row[0]);payload["prospect_budget_ledger"]=1
    payload.setdefault("results",[]).append({"item":item,"status":"research_reserved"})
    repo.save_prospect_reservation(run_id,json.dumps(payload,ensure_ascii=False))
