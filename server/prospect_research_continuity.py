"""Read-only resource-event accounting and queue ranking. Only explicitly proven no-execution events are excluded; real and uncertain attempts retain the same daily hard cap."""
from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
import account_limit_config as LIMIT
import database_access as DB_ACCESS
import json
import pg_advisory_locks as PG_LOCKS
from collections import Counter
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

VERSION = "prospect-research-continuity-v4-split-paced"
TRIAGE_MAX_SHARE_DENOMINATOR = 4
STOCK_DAILY_RATIO = 0.25             # 存量复核日上限 = 当前待复核存量 × 25%
STOCK_MAX_SHARE = 0.45               # 存量池最高占总预算 45%，留 >=55% 给新挖潜客
NEW_DISCOVERED_MULTIPLIER = 2.0      # 新挖潜客日上限随当日新挖数 × 2.0 动态扩容
INTRADAY_RELEASE_END_HOUR = 22.0     # 北京时间 00:00–22:00 平滑分时段逐步释放
INTRADAY_MIN_RELEASE_RATIO = 1.0 / 12.0  # 00:00 初始仅释放 ~8.3%，避免 0 点扎堆
STOCK_SNAPSHOT_TTL_SECONDS = 30.0    # 权威 review_triage 存量快照最大有效期（秒）

_STOCK_CACHE_LOCK = threading.Lock()
_STOCK_SNAPSHOT_CACHE: dict[tuple[str, str], tuple[int, float]] = {}


def _db_cache_key(conn) -> str:
    try:
        dialect = DB_ACCESS.db_dialect(conn)
        if dialect == "postgresql":
            schema = getattr(conn, "schema", "public") or "public"
            return f"pg:{schema}"
        row = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
        return f"sqlite:{row or id(conn)}"
    except Exception:
        return f"conn:{id(conn)}"


def clear_stock_snapshot_cache() -> None:
    with _STOCK_CACHE_LOCK:
        _STOCK_SNAPSHOT_CACHE.clear()


def record_authoritative_stock_backlog(
    conn,
    day: str,
    count: int,
    *,
    captured_at: float | None = None,
) -> float:
    ts = time.monotonic() if captured_at is None else float(captured_at)
    key = (str(day), _db_cache_key(conn))
    with _STOCK_CACHE_LOCK:
        _STOCK_SNAPSHOT_CACHE[key] = (max(0, int(count)), ts)
    return ts


def resolve_authoritative_stock_backlog(
    conn,
    day: str,
    *,
    caller_stock: int | None = None,
    caller_captured_at: float | None = None,
    max_age_seconds: float = STOCK_SNAPSHOT_TTL_SECONDS,
    allow_live_queue_scan: bool = True,
) -> tuple[int, str, bool]:
    """Resolve authoritative executable `review_triage` backlog OUTSIDE any advisory lock.

    Order:
    1. Caller-provided snapshot (if fresh within `max_age_seconds`, or explicit override).
    2. Short-TTL process cache populated by recent `queue_snapshot(limit=500)`.
    3. Fresh `agent_work_service.queue_snapshot(limit=500)` when full CRM schema exists.
       If the live scan fails on a full CRM DB, fail conservatively `(0, 'queue_snapshot_failed', True)`
       instead of silently falling back to approximate SQL.
    4. Pre-today `_live_pool_counts` ONLY on minimal unit-test schemas lacking full CRM tables.
    """
    now_mono = time.monotonic()
    if caller_stock is not None:
        if caller_captured_at is None or (now_mono - float(caller_captured_at)) <= max_age_seconds:
            return max(0, int(caller_stock)), "caller_snapshot", False

    key = (str(day), _db_cache_key(conn))
    with _STOCK_CACHE_LOCK:
        cached = _STOCK_SNAPSHOT_CACHE.get(key)
    if cached is not None and (now_mono - cached[1]) <= max_age_seconds:
        return cached[0], "queue_snapshot_cache", False

    has_full_schema = False
    try:
        has_full_schema = (
            DB_ACCESS.table_exists(conn, "prospect_candidates")
            and DB_ACCESS.table_exists(conn, "customers")
            and DB_ACCESS.table_exists(conn, "tasks")
        )
    except Exception:
        has_full_schema = False

    if allow_live_queue_scan and has_full_schema:
        try:
            import agent_work_service as AWS
            q = AWS.queue_snapshot(limit=500)
            count = max(0, int((q.get("counts") or {}).get("review_triage") or 0))
            record_authoritative_stock_backlog(conn, day, count, captured_at=now_mono)
            return count, "queue_snapshot_live", False
        except Exception as exc:
            logger.warning(
                "prospect_authoritative_stock_scan_failed day=%s err_type=%s err=%s",
                day, type(exc).__name__, str(exc)[:200],
            )
            return 0, "queue_snapshot_failed", True

    live_stock, _live_disc, live_failed = _live_pool_counts(conn, day)
    if live_failed:
        return 0, "stats_failed", True
    return live_stock, "fallback_sql_pre_today", False


def intraday_release_ratio(
    *,
    day: str,
    timezone: str = "Asia/Shanghai",
    as_of: dt.datetime | None = None,
) -> float:
    """Progressive intraday release curve across [00:00, 22:00] local time.

    Past/future dates return 1.0 so historical audits and replays remain exact.
    Current business day starts at ~8.3% at 00:00 and ramps smoothly to 100% by 21:00+.
    """
    zone = ZoneInfo(timezone)
    now_local = as_of.astimezone(zone) if as_of is not None else dt.datetime.now(zone)
    today_str = now_local.date().isoformat()
    if str(day) != today_str:
        return 1.0
    elapsed_hours = now_local.hour + (now_local.minute / 60.0)
    return min(1.0, max(INTRADAY_MIN_RELEASE_RATIO, (elapsed_hours + 1.0) / INTRADAY_RELEASE_END_HOUR))


def released_slots_for_time(daily_cap: int, ratio: float) -> int:
    cap = max(0, int(daily_cap))
    if cap <= 0:
        return 0
    r = min(1.0, max(0.0, float(ratio)))
    if r >= 1.0:
        return cap
    return min(cap, max(1, math.ceil(cap * r)))


def triage_daily_cap(
    hard_cap: int,
    *,
    stock_backlog: int | None = None,
    stats_failed: bool = False,
) -> int:
    """Separate daily cap for existing stock prospect triage (strictly per approved rule).

    - Approved rule: `ceil(stock_backlog * 25%)`, capped at 45% of `total_budget`,
      and strictly `0` when `stock_backlog == 0`. No unauthorized floor.
    - When `stats_failed=True`: fail conservatively and return `0` (never expand quota).
    - When `stock_backlog is None` (explicitly no backlog context supplied, e.g. pure ratio call):
      returns 25% of total budget (bounded by 45%).
    """
    if stats_failed:
        return 0
    total = max(0, int(hard_cap))
    if total < TRIAGE_MAX_SHARE_DENOMINATOR:
        return 0
    max_stock_cap = max(1, int(total * STOCK_MAX_SHARE))
    if stock_backlog is not None:
        backlog = max(0, int(stock_backlog))
        if backlog == 0:
            return 0
        dynamic = math.ceil(backlog * STOCK_DAILY_RATIO)
        return min(max_stock_cap, dynamic)
    return min(max_stock_cap, total // TRIAGE_MAX_SHARE_DENOMINATOR)


def new_research_daily_cap(
    hard_cap: int,
    *,
    today_discovered: int | None = None,
    stock_cap: int | None = None,
) -> int:
    """Separate daily cap for newly discovered prospects (`contacts` / `deep_research`).

    - Strictly isolated from the stock triage pool (`stock_cap + new_cap <= total`).
    - Scales dynamically with `today_discovered * 2.0 + 20`, with a healthy floor so
      freshly discovered prospects or carryover from yesterday never stall at 0.
    """
    total = max(0, int(hard_cap))
    if total <= 0:
        return 0
    reserved_stock = int(stock_cap) if stock_cap is not None else triage_daily_cap(total)
    new_ceiling = max(0, total - reserved_stock)
    if new_ceiling <= 0:
        return 0
    if today_discovered is None:
        return new_ceiling
    discovered = max(0, int(today_discovered))
    if total < 20:
        return new_ceiling
    base_floor = min(new_ceiling, max(12, total // 5))
    dynamic = math.ceil(discovered * NEW_DISCOVERED_MULTIPLIER) + 20
    return min(new_ceiling, max(base_floor, dynamic))


def _scalar(row) -> int:
    if row is None:
        return 0
    if isinstance(row, dict):
        return int(next(iter(row.values()), 0) or 0)
    return int(row[0] or 0)


def _live_pool_counts(conn, day: str) -> tuple[int, int, bool]:
    """Read-only counts of pre-today stock triage pool and today's newly added prospects.

    Returns `(stock_backlog, today_discovered, stats_failed)`.
    - Excludes prospects created on `day` from `stock_backlog` to prevent double-counting.
    - Distinguishes real zero stock (`(0, N, False)`) from query failure (`(0, 0, True)`).
    """
    day_start = day + " 00:00:00"
    next_day = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat() + " 00:00:00"
    try:
        if not DB_ACCESS.table_exists(conn, "prospect_candidates"):
            return 0, 0, True
        stock_row = conn.execute(
            """SELECT COUNT(*) FROM prospect_candidates
               WHERE crm_customer_id IS NULL
                 AND discovery_status = 'discovered'
                 AND COALESCE(contact_research_status, '') NOT IN ('review_triaged', 'exhausted')
                 AND COALESCE(created_at, '') < ?""",
            (day_start,),
        ).fetchone()
        disc_row = conn.execute(
            """SELECT COUNT(*) FROM prospect_candidates
               WHERE created_at >= ? AND created_at < ?""",
            (day_start, next_day),
        ).fetchone()
        return _scalar(stock_row), _scalar(disc_row), False
    except Exception as exc:
        logger.warning(
            "prospect_pool_count_failed day=%s err_type=%s err=%s",
            day, type(exc).__name__, str(exc)[:200],
        )
        return 0, 0, True


def _json(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _curated_channel_priority_bonus(item: dict) -> int:
    """Prioritize high-signal curated sources (Exhibitions, Google Maps, Associations)
    ahead of generic web-search stock backlog within the same market band."""
    ev_types = {str(e).strip().lower() for e in (item.get("evidence_types") or []) if e}
    signals = " ".join(str(s).strip().lower() for s in (item.get("buyer_fit_signals") or []) if s)
    if any(e in {"exhibition", "exhibition_directory"} or "exhibition" in e for e in ev_types) or any(
        tok in signals for tok in ("public_exhibition", "kshow", "fakuma", "plast", "equiplast", "koplas", "creativeworld", "christmasworld", "ambiente")
    ):
        return 30
    if "google_maps_places" in ev_types or "google_maps" in signals or "maps_" in signals:
        return 28
    if any(e in {"association", "association_directory"} or "association" in e for e in ev_types) or "stockist" in signals:
        return 22
    return 0


def quality_priority(item: dict) -> int:
    """Deterministic FIRST-PARTY quality tie-breaker, not an eligibility gate.

    Applies to both new prospect research (`deep_research`, `contacts`) and
    existing stock triage (`review_triage`) so higher-quality, better-evidenced
    candidates always get researched first.
    """
    state = str(item.get("state") or item.get("agent_state") or "")
    if state not in {"deep_research", "contacts", "review_triage"}:
        return 0
    attempts = int(item.get("contact_research_attempts") or 0)
    if state in {"deep_research", "contacts"} and attempts >= 2:
        return 0
    action = str(item.get("qg03_next_action") or "")
    score = (
        (26 if item.get("country_validation_status") == "confirmed" else 0)
        + (26 if item.get("buyer_fit") in {"target_buyer", "distributor_buyer"} else 0)
        + (12 if item.get("qg03_identity_verified") else 0)
        + (12 if attempts == 0 else (4 if attempts == 1 else 0))
        + min(2, max(0, int(item.get("qg03_official_pages") or 0))) * 14
        + _curated_channel_priority_bonus(item)
    )
    if state == "review_triage":
        tier = str(item.get("review_tier") or "").strip().lower()
        if tier == "high":
            score += 20
        elif tier == "medium":
            score += 8
        crs = str(item.get("contact_research_status") or "").strip().lower()
        if crs == "contact_found":
            score += 18
        elif crs == "general_contact_only":
            score += 10
        elif crs == "not_started":
            score += 6
        if attempts >= 3:
            score = max(0, score - 10)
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


def budget_snapshot(
    conn,
    *,
    day: str,
    timezone: str,
    hard_cap: int,
    repository=None,
    stock_backlog: int | None = None,
    today_discovered: int | None = None,
    as_of: dt.datetime | None = None,
    stock_stats_failed: bool = False,
    stock_source_override: str | None = None,
) -> dict:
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
            return _budget_snapshot(
                conn,day=day,timezone=timezone,hard_cap=hard_cap,
                repository=repo,configuration=_budget_config(conn,store=store),
                stock_backlog=stock_backlog,today_discovered=today_discovered,as_of=as_of,
                stock_stats_failed=stock_stats_failed,
                stock_source_override=stock_source_override,
            )
    return _budget_snapshot(
        conn,day=day,timezone=timezone,hard_cap=hard_cap,
        repository=repo,configuration=_budget_config(conn),
        stock_backlog=stock_backlog,today_discovered=today_discovered,as_of=as_of,
        stock_stats_failed=stock_stats_failed,
        stock_source_override=stock_source_override,
    )


def _budget_config(conn,*,store=None):
    if store is None:
        configured=LIMIT.enabled(conn)
        return (LIMIT.read(conn),[a["id"] for a in LIMIT.accounts(conn)]) if configured else (None,[])
    if store.conn is not conn:raise ValueError("Prospect configuration connection mismatch")
    with store.snapshot():
        return (store.config(),[a["id"] for a in store.accounts()]) if store.configured() else (None,[])


def _budget_snapshot(
    conn,
    *,
    day,
    timezone,
    hard_cap,
    repository,
    configuration,
    stock_backlog: int | None = None,
    today_discovered: int | None = None,
    as_of: dt.datetime | None = None,
    stock_stats_failed: bool = False,
    stock_source_override: str | None = None,
):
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
    total_budget = int(hard_cap) * (len(owners) if scope == "per_account" else 1)
    stats_failed = False
    stock_source = "caller_snapshot"
    if stock_backlog is None or today_discovered is None:
        live_stock, live_discovered, live_failed = _live_pool_counts(conn, day)
    else:
        live_stock, live_discovered, live_failed = int(stock_backlog), int(today_discovered), False
    if stock_backlog is None:
        eff_stock = live_stock
        stats_failed = live_failed
        stock_source = "stats_failed" if live_failed else "fallback_sql_pre_today"
    else:
        eff_stock = max(0, int(stock_backlog))
        if stock_stats_failed:
            stats_failed = True
            stock_source = stock_source_override or "stats_failed"
        elif stock_source_override:
            stock_source = stock_source_override
    eff_discovered = max(0, int(today_discovered)) if today_discovered is not None else live_discovered
    triage_cap = triage_daily_cap(
        total_budget,
        stock_backlog=eff_stock,
        stats_failed=stats_failed,
    )
    new_cap = new_research_daily_cap(
        total_budget,
        today_discovered=eff_discovered,
        stock_cap=triage_cap,
    )
    release_ratio = intraday_release_ratio(day=day, timezone=timezone, as_of=as_of)
    triage_released = released_slots_for_time(triage_cap, release_ratio)
    new_released = released_slots_for_time(new_cap, release_ratio)
    new_events = max(0, chargeable_events - triage_events)
    triage_remaining = min(remaining, max(0, triage_released - triage_events))
    new_remaining = min(remaining, max(0, new_released - new_events))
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
        "split_budget_pools": True,
        "intraday_paced_release": True,
        "intraday_release_ratio": round(release_ratio, 4),
        "stock_backlog": eff_stock,
        "stock_source": stock_source,
        "stock_stats_failed": stats_failed,
        "today_discovered": eff_discovered,
        "triage_event_spend": triage_events,
        "triage_daily_cap": triage_cap,
        "triage_released_cap": triage_released,
        "triage_remaining_slots": triage_remaining,
        "new_research_event_spend": new_events,
        "new_daily_cap": new_cap,
        "new_released_cap": new_released,
        "new_remaining_slots": new_remaining,
        "released_remaining_slots": min(remaining, triage_remaining + new_remaining),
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


def configured_snapshot(
    conn,
    day,
    timezone,
    hard_cap,
    productive_count=0,
    *,
    repository=None,
    stock_backlog: int | None = None,
    today_discovered: int | None = None,
    as_of: dt.datetime | None = None,
    stock_stats_failed: bool = False,
    stock_source_override: str | None = None,
):
    snap=budget_snapshot(
        conn,
        day=day,
        timezone=timezone,
        hard_cap=hard_cap,
        repository=repository,
        stock_backlog=stock_backlog,
        today_discovered=today_discovered,
        as_of=as_of,
        stock_stats_failed=stock_stats_failed,
        stock_source_override=stock_source_override,
    )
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
    snap["triage_remaining_slots"]=min(snap["remaining_slots"], snap["triage_remaining_slots"])
    snap["new_remaining_slots"]=min(snap["remaining_slots"], snap["new_remaining_slots"])
    snap["released_remaining_slots"]=min(snap["remaining_slots"], snap["triage_remaining_slots"] + snap["new_remaining_slots"])
    return snap


def _pool_allows(item: dict, snap: dict) -> bool:
    state = str(item.get("state") or "")
    if state == "cached_channel_verification":
        return True
    if state == "review_triage":
        return int(snap.get("triage_remaining_slots") or 0) > 0
    return int(snap.get("new_remaining_slots") or 0) > 0


def eligible_items(conn, items, *, stock_backlog: int | None = None, today_discovered: int | None = None):
    if not LIMIT.enabled(conn):return items
    import daily_acquisition_service as DAS
    policy=DAS.get_policy(conn)
    day=DAS.business_date(timezone=policy["timezone"])
    metrics=DAS._funnel_metrics(conn,day,policy)
    eff_stock = stock_backlog
    if eff_stock is None:
        # Derive real executable review_triage count from passed queue items when available.
        eff_stock = sum(1 for x in (items or []) if str(x.get("state") or "") == "review_triage")
    snap=configured_snapshot(
        conn,day,policy["timezone"],policy["daily_research_hard_cap"],metrics["researched"],
        stock_backlog=eff_stock,
        today_discovered=metrics.get("discovered") if today_discovered is None else today_discovered,
    )
    return [i for i in items if not research_item(i) or (
        snap["remaining_slots"]>0
        and _pool_allows(i, snap)
        and (snap["configured_scope"]=="company" or
             snap["owner_remaining"].get(assign_budget_owner(conn,i,snap),0)>0))]


def reserve(
    conn,
    run_id,
    item,
    *,
    stock_backlog: int | None = None,
    stock_backlog_captured_at: float | None = None,
    today_discovered: int | None = None,
    stock_snapshot_ttl_seconds: float = STOCK_SNAPSHOT_TTL_SECONDS,
):
    """Atomically persist a chargeable pending event before any research.

    Uses PostgreSQL transaction-scoped advisory lock (`PROSPECT_BUDGET_RESERVE_LOCK`)
    so concurrent workers/processes cannot over-allocate across the shared budget ledger.
    Authoritative `review_triage` backlog is resolved BEFORE entering the locked
    transaction (with a bounded 30s TTL cache) so admission never drifts to approximate
    SQL on live databases and never holds locks during heavyweight queue scans.
    """
    if not LIMIT.enabled(conn) or not research_item(item):return item
    import daily_acquisition_service as DAS
    # Pre-resolve authoritative pool inputs OUTSIDE the advisory lock.
    policy = DAS.get_policy(conn)
    day = DAS.business_date(timezone=policy["timezone"])
    pre_stock, stock_src, stock_failed = resolve_authoritative_stock_backlog(
        conn,
        day,
        caller_stock=stock_backlog,
        caller_captured_at=stock_backlog_captured_at,
        max_age_seconds=stock_snapshot_ttl_seconds,
        allow_live_queue_scan=True,
    )
    pre_discovered = today_discovered
    if pre_discovered is None:
        _, live_discovered, live_failed = _live_pool_counts(conn, day)
        pre_discovered = 0 if live_failed else live_discovered
    conn.execute("BEGIN IMMEDIATE")
    try:
        PG_LOCKS.acquire_xact_lock(conn, PG_LOCKS.PROSPECT_BUDGET_RESERVE_LOCK)
        metrics=DAS._funnel_metrics(conn,day,policy)
        snap=configured_snapshot(
            conn,day,policy["timezone"],policy["daily_research_hard_cap"],metrics["researched"],
            stock_backlog=pre_stock,
            today_discovered=metrics.get("discovered") if pre_discovered is None else pre_discovered,
            stock_stats_failed=stock_failed,
            stock_source_override=stock_src,
        )
        owner=assign_budget_owner(conn,item,snap)
        if snap["remaining_slots"]<=0 or (snap["configured_scope"]=="per_account" and
                (not owner or snap["owner_remaining"].get(owner,0)<=0)):
            conn.rollback()
            return None
        if not _pool_allows(item, snap):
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
