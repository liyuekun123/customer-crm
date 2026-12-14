"""Independent background acquisition worker for Lanjing Google Maps narrow-vertical discovery.

Architectural boundary (owner-approved 2026-12-11):
- Runs COMPLETELY INDEPENDENTLY from exhibition/association/web-search `daily_acquisition`:
  * Does NOT register in `discovery_source_registry` (never competes for `daily_acquisition`
    source slots or cooldowns).
  * Does NOT insert `pending`/`running` rows into `discovery_runs` (never blocks
    `prospect_discovery_worker` or `daily_acquisition`).
  * Persists its own cursors, pause switch, and compact run ledger in `discovery_settings`
    (`setting_key='lanjing_maps_independent_state'`).
- Produces verified SME candidates directly into `prospect_candidates` + `prospect_evidence`
  (linked to an atomic completed `discovery_runs` audit row with
  `created_by='google_maps_independent'`), reusing CRM's exact deduplication and website
  verification checks so candidates flow cleanly into downstream research/promotion.
- Safety invariants:
  * Never touches `customers` directly, never approves, never schedules, never sends.
  * Respects `release_drain.bg_holding("crm")` and `crm_runtime_control.automation_enabled()`.
  * Respects the shared Google Places free-tier quota (1,000/month shared with Ouyuan,
    10/day for Lanjing) with automatic Serper fallback.
  * Never silently swallows exceptions: logs rate-limited warnings + updates structured status.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

from db import IdGen, get_conn, now_str
import crm_runtime_control as RUNTIME_CONTROL
import prospect_discovery_service as PDS
import prospect_lanjing_maps_provider as PLANJING_MAPS
import prospect_website_research as PWR

VERSION = "lanjing-maps-independent-worker-v1"
CREATED_BY = "google_maps_independent"
STATE_SETTING_KEY = "lanjing_maps_independent_state"

_ENABLED = os.environ.get("CRM_LANJING_MAPS_WORKER_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
_INTERVAL_SECONDS = max(300, int(os.environ.get("CRM_LANJING_MAPS_INTERVAL_SECONDS", "5400")))
_INITIAL_DELAY_SECONDS = max(10, int(os.environ.get("CRM_LANJING_MAPS_INITIAL_DELAY_SECONDS", "90")))
_DEFAULT_MAX_NEW_PER_TICK = max(1, min(20, int(os.environ.get("CRM_LANJING_MAPS_MAX_NEW_PER_TICK", "20"))))

# Deterministic priority rotation across Lanjing's 15 priority markets
PRIORITY_MARKET_ORDER: tuple[str, ...] = (
    "Germany",
    "Italy",
    "Malaysia",
    "South Korea",
    "Vietnam",
    "France",
    "Spain",
    "Netherlands",
    "Belgium",
    "Poland",
    "Portugal",
    "Czech Republic",
    "United Kingdom",
    "Romania",
    "Singapore",
)

logger = logging.getLogger(__name__)
_stop = threading.Event()
_wake = threading.Event()
_thread: threading.Thread | None = None
_run_lock = threading.Lock()
_state_lock = threading.Lock()
_WARN_LAST_TS: dict[str, float] = {}

_runtime_state: dict[str, Any] = {
    "version": VERSION,
    "enabled": _ENABLED,
    "running": False,
    "interval_seconds": _INTERVAL_SECONDS,
    "last_tick_at": None,
    "last_action": "not_started",
    "last_country": None,
    "last_run_id": None,
    "last_created": 0,
    "last_error": None,
    "ticks_executed": 0,
    "ticks_errored": 0,
}


def _warn_throttled(key: str, msg: str, *args: Any, interval_sec: float = 60.0) -> None:
    now = time.monotonic()
    with _state_lock:
        last = _WARN_LAST_TS.get(key, 0.0)
        if now - last < interval_sec:
            return
        _WARN_LAST_TS[key] = now
    logger.warning(msg, *args)


def _set_runtime(**kwargs: Any) -> None:
    with _state_lock:
        _runtime_state.update(kwargs)


def _default_persisted_state() -> dict[str, Any]:
    return {
        "version": VERSION,
        "paused": False,
        "market_index": 0,
        "cursors": {},
        "total_runs": 0,
        "total_scanned": 0,
        "total_created": 0,
        "total_deduped": 0,
        "total_filtered": 0,
        "last_run_at": None,
        "last_country": None,
        "last_error": None,
        "recent_runs": [],
    }


def load_persisted_state(conn) -> dict[str, Any]:
    base = _default_persisted_state()
    try:
        row = conn.execute(
            "SELECT value_json FROM discovery_settings WHERE setting_key=?",
            (STATE_SETTING_KEY,),
        ).fetchone()
        if row and row["value_json"]:
            raw = json.loads(row["value_json"])
            if isinstance(raw, dict):
                base.update(raw)
                if not isinstance(base.get("cursors"), dict):
                    base["cursors"] = {}
                if not isinstance(base.get("recent_runs"), list):
                    base["recent_runs"] = []
    except Exception as exc:
        _warn_throttled("load_state", "Failed loading lanjing_maps_independent_state: %s: %s", type(exc).__name__, exc)
    return base


def save_persisted_state(conn, state: dict[str, Any]) -> None:
    from database_access import sql_for

    now = now_str()
    compact = dict(state)
    compact["recent_runs"] = list(compact.get("recent_runs") or [])[:15]
    payload = json.dumps(compact, ensure_ascii=False)
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT INTO discovery_settings(setting_key, value_json, updated_at)
                      VALUES(?, ?, ?)
                      ON CONFLICT(setting_key) DO UPDATE
                        SET value_json=excluded.value_json, updated_at=excluded.updated_at""",
            pg="""INSERT INTO discovery_settings(setting_key, value_json, updated_at)
                  VALUES(%s, %s, %s)
                  ON CONFLICT (setting_key) DO UPDATE
                    SET value_json=EXCLUDED.value_json, updated_at=EXCLUDED.updated_at""",
        ),
        (STATE_SETTING_KEY, payload, now),
    )


def set_paused(conn, paused: bool) -> dict[str, Any]:
    state = load_persisted_state(conn)
    state["paused"] = bool(paused)
    save_persisted_state(conn, state)
    conn.commit()
    return {
        "ok": True,
        "paused": state["paused"],
        "version": VERSION,
    }


def _enabled_priority_markets(conn) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT country FROM discovery_countries WHERE is_enabled=1"
        ).fetchall()
        enabled_set = {str(r["country"] or "").strip() for r in rows}
    except Exception as exc:
        _warn_throttled("enabled_markets", "Failed querying discovery_countries: %s", type(exc).__name__)
        enabled_set = set()
    if not enabled_set:
        return [c for c in PRIORITY_MARKET_ORDER if c in PLANJING_MAPS.COUNTRY_PLACES_CONFIG]
    active = [
        c for c in PRIORITY_MARKET_ORDER
        if c in PLANJING_MAPS.COUNTRY_PLACES_CONFIG and c in enabled_set
    ]
    return active or [c for c in PRIORITY_MARKET_ORDER if c in PLANJING_MAPS.COUNTRY_PLACES_CONFIG]


def _select_next_market(conn, state: dict[str, Any], requested_country: str | None = None) -> tuple[str | None, int]:
    if requested_country:
        clean = str(requested_country).strip()
        for c in PLANJING_MAPS.COUNTRY_PLACES_CONFIG:
            if c.lower() == clean.lower():
                return c, int(state.get("market_index") or 0)
        raise ValueError(f"Unsupported Google Maps priority country: {clean}")
    markets = _enabled_priority_markets(conn)
    if not markets:
        return None, 0
    idx = int(state.get("market_index") or 0) % len(markets)
    return markets[idx], (idx + 1) % len(markets)


def _pick_domain_email(emails: list[str], domain: str) -> str | None:
    clean_dom = str(domain or "").strip().lower()
    usable: list[str] = []
    for raw in emails or []:
        e = str(raw or "").strip().lower()
        if not e or "@" not in e:
            continue
        if any(bad in e for bad in ("example.", "yoursite.", "domain.tld", "wixpress", "sentry")):
            continue
        usable.append(e)
    if not usable:
        return None
    # Prefer non-sales domain-matching corporate address
    same_dom = [e for e in usable if clean_dom and e.endswith("@" + clean_dom)]
    non_sales = [e for e in same_dom if not e.startswith(("sales@", "marketing@", "export@"))]
    if non_sales:
        return non_sales[0]
    if same_dom:
        return same_dom[0]
    return usable[0]


def _pick_phone(maps_phone: str | None, site_phones: list[str]) -> str | None:
    if maps_phone and str(maps_phone).strip():
        return str(maps_phone).strip()[:60]
    for p in site_phones or []:
        if p and str(p).strip():
            return str(p).strip()[:60]
    return None


def _website_nonbuyer_check(research: dict[str, Any], maps_signals: list[str]) -> tuple[bool, str]:
    """Double-check fetched homepage against machinery / supplier-peer / obvious non-buyers."""
    text = str(research.get("combined_text") or "").strip()
    if not text:
        return True, "maps_only_unverified_site"
    lower = text.casefold()
    # Reject explicit machinery-only sites unless strong masterbatch/compound signals exist
    has_core = any(
        s in maps_signals
        for s in ("maps_masterbatch_manufacturer", "maps_polymer_compounder", "maps_agricultural_film")
    )
    machinery_only = (
        any(tok in lower for tok in ("injection molding machine", "plastic machinery", "extrusion line manufacturer", "mould maker", "mold manufacturer"))
        and not any(tok in lower for tok in ("masterbatch", "compound", "compounding", "pvc compound", "agricultural film"))
    )
    if machinery_only:
        return False, "website_machinery_nonbuyer"
    ctype = PDS.classify_company_type(text)
    bfit = PDS.classify_buyer_fit(text, ctype, [])
    if bfit.get("fit") == "supplier_peer" and not has_core:
        return False, "website_supplier_peer"
    return True, "website_verified"


def _load_active_discovery_products(conn) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code"
        ).fetchall()
        return [dict(r) for r in rows]
    except Exception as exc:
        _warn_throttled("active_products", "Failed loading active discovery_products: %s", type(exc).__name__)
        return []


def _resolve_preferred_website(original_url: str, research: dict[str, Any], domain: str) -> str:
    """Prefer the actual https:// URL returned by website research when same domain."""
    cand_urls: list[str] = []
    if research.get("website"):
        cand_urls.append(str(research.get("website") or "").strip())
    for pg in research.get("pages") or []:
        u = str(pg.get("url") or "").strip()
        if u:
            cand_urls.append(u)
    clean_dom = str(domain or "").strip().lower().removeprefix("www.")
    for u in cand_urls:
        if u.lower().startswith("https://"):
            host = (urlparse(u).hostname or "").lower().removeprefix("www.")
            if not clean_dom or host == clean_dom:
                return u
    return original_url


def _persist_website_research_artifacts(
    conn,
    *,
    alloc_id_fn: Callable[[IdGen], str],
    ev_gen: IdGen,
    match_gen: IdGen,
    candidate_id: str,
    research: dict[str, Any],
    run_id: str | None,
    observed_at: str,
    provenance: str = CREATED_BY,
) -> dict[str, int]:
    """Persist fetched first-party website_page rows & product matches so downstream
    category-evidence and product-readiness promotion gates see real official pages."""
    pages_saved = 0
    matches_saved = 0
    seen_urls: set[str] = set()
    try:
        existing_rows = conn.execute(
            "SELECT source_url FROM prospect_evidence WHERE candidate_id=? AND evidence_type='website_page'",
            (candidate_id,),
        ).fetchall()
        seen_urls = {str(r[0] or "").strip() for r in existing_rows if r[0]}
    except Exception as exc:
        _warn_throttled("existing_wp_check", "Failed checking existing website_page rows: %s", type(exc).__name__)

    for page in research.get("pages") or []:
        purl = str(page.get("url") or "").strip()
        ptext = str(page.get("text") or "").strip()
        if not purl or not ptext or purl in seen_urls:
            continue
        seen_urls.add(purl)
        conn.execute(
            """INSERT INTO prospect_evidence (
                   id, candidate_id, product_code, evidence_type, source_url,
                   source_title, raw_text, confidence, metadata_json,
                   provenance, observed_at, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                alloc_id_fn(ev_gen),
                candidate_id,
                None,
                "website_page",
                purl,
                str(page.get("page_type") or "homepage")[:120],
                ptext[:8000],
                0.80,
                json.dumps({"run_id": run_id, "channel": provenance, "page_type": page.get("page_type")}, ensure_ascii=False),
                provenance,
                observed_at,
                observed_at,
            ),
        )
        pages_saved += 1

    for match in research.get("matches") or []:
        product_code = str(match.get("product_code") or "").strip()
        match_type = str(match.get("match_type") or "").strip().lower()
        if not product_code or match_type not in {"strong", "moderate"}:
            continue
        score = int(match.get("match_score") or 0)
        reason = str(match.get("reason") or "")[:400]
        ev_list = list(match.get("evidence") or [])
        ev_cnt = max(1, len(ev_list))
        existing_m = conn.execute(
            "SELECT id, match_score FROM prospect_product_matches WHERE candidate_id=? AND product_code=?",
            (candidate_id, product_code),
        ).fetchone()
        if existing_m:
            if score > int(existing_m["match_score"] or 0):
                conn.execute(
                    """UPDATE prospect_product_matches
                       SET match_type=?, match_score=?, reason=?, evidence_count=?, updated_at=?
                       WHERE id=?""",
                    (match_type, score, reason, ev_cnt, observed_at, existing_m["id"]),
                )
        else:
            conn.execute(
                """INSERT INTO prospect_product_matches (
                       id, candidate_id, product_code, match_type, match_score,
                       reason, evidence_count, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    alloc_id_fn(match_gen),
                    candidate_id,
                    product_code,
                    match_type,
                    score,
                    reason,
                    ev_cnt,
                    observed_at,
                    observed_at,
                ),
            )
            matches_saved += 1
        for hit in ev_list[:2]:
            hit_url = str(hit.get("source_url") or "").strip()
            if not hit_url:
                continue
            dup_ev = conn.execute(
                """SELECT 1 FROM prospect_evidence
                   WHERE candidate_id=? AND evidence_type='website_product_match'
                     AND product_code=? AND source_url=? LIMIT 1""",
                (candidate_id, product_code, hit_url),
            ).fetchone()
            if dup_ev:
                continue
            conn.execute(
                """INSERT INTO prospect_evidence (
                       id, candidate_id, product_code, evidence_type, source_url,
                       source_title, raw_text, confidence, metadata_json,
                       provenance, observed_at, created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    alloc_id_fn(ev_gen),
                    candidate_id,
                    product_code,
                    "website_product_match",
                    hit_url,
                    str(hit.get("page_type") or "products")[:120],
                    json.dumps(
                        {
                            "reason": hit.get("reason") or reason,
                            "matched_terms": hit.get("matched_terms") or [],
                            "match_type": hit.get("match_type") or match_type,
                            "run_id": run_id,
                        },
                        ensure_ascii=False,
                    ),
                    0.90 if match_type == "strong" else 0.75,
                    json.dumps({"run_id": run_id, "channel": provenance}, ensure_ascii=False),
                    provenance,
                    observed_at,
                    observed_at,
                ),
            )
    return {"pages_saved": pages_saved, "matches_saved": matches_saved}


def _maps_backlog_thresholds() -> tuple[int, int]:
    pause_at = max(10, int(os.environ.get("CRM_MAPS_MAX_UNRESEARCHED_BACKLOG", "80") or 80))
    resume_at = max(5, min(pause_at - 10, int(os.environ.get("CRM_MAPS_RESUME_UNRESEARCHED_BACKLOG", "60") or 60)))
    return pause_at, resume_at


def _maps_unresearched_backlog(conn) -> int:
    try:
        row = conn.execute(
            """SELECT COUNT(*) FROM prospect_candidates pc
               JOIN discovery_runs dr ON dr.id = pc.discovery_run_id
               WHERE dr.created_by = ?
                 AND pc.crm_customer_id IS NULL
                 AND pc.discovery_status IN ('discovered', 'qualified')
                 AND COALESCE(pc.contact_research_attempts, 0) = 0""",
            (CREATED_BY,),
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as exc:
        _warn_throttled("maps_backlog_count", "Failed counting Google Maps unresearched backlog: %s", type(exc).__name__)
        return 0


def run_once(
    conn=None,
    *,
    country: str | None = None,
    max_new: int | None = None,
    verify_websites: bool = True,
    respect_pause: bool = False,
    recover_fn: Callable[..., dict[str, Any]] | None = None,
    research_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one bounded, completely independent Google Maps acquisition tick."""
    own_conn = conn is None
    if not _run_lock.acquire(blocking=False):
        return {"ok": True, "skipped": "already_running", "created": 0}
    started = now_str()
    try:
        if own_conn:
            conn = get_conn()
        state = load_persisted_state(conn)
        if respect_pause and state.get("paused"):
            _set_runtime(last_tick_at=started, last_action="paused_by_operator")
            return {"ok": True, "skipped": "paused_by_operator", "created": 0}

        if respect_pause:
            pause_at, resume_at = _maps_backlog_thresholds()
            maps_backlog = _maps_unresearched_backlog(conn)
            was_waiting = bool(state.get("backlog_waiting"))
            if maps_backlog >= pause_at or (was_waiting and maps_backlog >= resume_at):
                if not was_waiting:
                    state["backlog_waiting"] = True
                    save_persisted_state(conn, state)
                    conn.commit()
                _set_runtime(
                    last_tick_at=started,
                    last_action="maps_backlog_waiting",
                    last_error=None,
                )
                return {
                    "ok": True,
                    "skipped": "maps_backlog_waiting",
                    "maps_unresearched_backlog": maps_backlog,
                    "pause_threshold": pause_at,
                    "resume_threshold": resume_at,
                    "created": 0,
                }
            if was_waiting:
                state["backlog_waiting"] = False
                save_persisted_state(conn, state)
                conn.commit()

        target_country, next_market_idx = _select_next_market(conn, state, requested_country=country)
        if not target_country:
            _set_runtime(last_tick_at=started, last_action="no_enabled_priority_markets")
            return {"ok": True, "skipped": "no_enabled_priority_markets", "created": 0}

        cfg = PLANJING_MAPS.COUNTRY_PLACES_CONFIG[target_country]
        source_id = f"SRC-LANJING-MAPS-{cfg['cc']}"
        source_stub = {
            "id": source_id,
            "country": target_country,
            "entry_url": f"https://maps.google.com/?q=lanjing-maps-{cfg['cc']}",
        }
        cursors = dict(state.get("cursors") or {})
        cur_cursor = dict(cursors.get(target_country) or {})
        cap = max(1, min(int(max_new or _DEFAULT_MAX_NEW_PER_TICK), 20))

        _set_runtime(running=True, last_tick_at=started, last_country=target_country, last_action="fetching_places")
        caller = recover_fn or PLANJING_MAPS.recover_source
        report = caller(source_stub, identity_limit=cap, scan_cursor=cur_cursor)

        status = str(report.get("status") or "")
        if status == "quota_waiting":
            err = str(report.get("error") or "google_places_quota_waiting")[:240]
            _set_runtime(
                running=False,
                last_action="quota_waiting",
                last_error=err,
            )
            return {
                "ok": True,
                "skipped": "quota_waiting",
                "country": target_country,
                "source_id": source_id,
                "reason": err,
                "created": 0,
            }
        if report.get("scan_cursor") is not None:
            cursors[target_country] = report["scan_cursor"]
        state["cursors"] = cursors
        if country is None:
            state["market_index"] = next_market_idx

        if status == "fetch_failed":
            err = str(report.get("error") or "maps_fetch_failed")[:240]
            state["last_run_at"] = now_str()
            state["last_country"] = target_country
            state["last_error"] = err
            save_persisted_state(conn, state)
            conn.commit()
            _set_runtime(
                running=False,
                last_action="fetch_failed",
                last_error=err,
                ticks_executed=int(_runtime_state["ticks_executed"]) + 1,
                ticks_errored=int(_runtime_state["ticks_errored"]) + 1,
            )
            return {
                "ok": False,
                "country": target_country,
                "source_id": source_id,
                "error": err,
                "created": 0,
            }

        resolutions = list(report.get("resolutions") or [])
        scanned_count = int(report.get("scanned_count") or len(resolutions))
        provider_filtered = int(report.get("filtered_out") or 0)
        provider_used = str(report.get("provider") or "google_places_official")
        query_used = str(report.get("query") or "")

        created_items: list[dict[str, Any]] = []
        deduped_count = 0
        website_rejected_count = 0
        seen_batch_domains: set[str] = set()

        # Evaluate candidates & probe websites BEFORE allocating PG display_id_counters
        # so network I/O never holds a row lock on `display_id_counters`.
        active_products = _load_active_discovery_products(conn)
        pending_inserts: list[dict[str, Any]] = []
        for row in resolutions:
            if len(pending_inserts) >= cap:
                break
            if row.get("status") != "verified":
                continue
            resolved = row.get("resolution") or {}
            ident = row.get("identity") or {}
            role = row.get("site_buyer_role") or {}
            website = str(resolved.get("website") or "").strip()
            domain = str(resolved.get("domain") or "").strip().lower()
            company_name = str(ident.get("company_name") or resolved.get("company_name") or "").strip()[:160]
            if not (website and domain and company_name):
                continue
            if domain in seen_batch_domains:
                deduped_count += 1
                continue

            dedup = PDS.dedup_candidate(conn, company_name=company_name, website=website)
            if dedup.get("status") != "new":
                deduped_count += 1
                seen_batch_domains.add(domain)
                continue

            maps_signals = list(role.get("signals") or [])
            research: dict[str, Any] = {}
            site_note = "maps_only"
            if verify_websites:
                try:
                    rf = research_fn or PWR.research_website
                    research = rf(website, active_products, max_pages=3) or {}
                    ok_site, site_note = _website_nonbuyer_check(research, maps_signals)
                    if not ok_site:
                        website_rejected_count += 1
                        seen_batch_domains.add(domain)
                        continue
                except Exception as exc:
                    site_note = f"site_probe_failed:{type(exc).__name__}"
                    _warn_throttled(
                        f"site_probe:{domain}",
                        "Google Maps candidate homepage probe failed (%s): %s",
                        domain, type(exc).__name__,
                    )

            website = _resolve_preferred_website(website, research, domain)
            seen_batch_domains.add(domain)
            fit = str(role.get("fit") or "target_buyer")
            if fit not in {"target_buyer", "distributor_buyer"}:
                fit = "target_buyer"
            ev_meta = resolved.get("evidence") or {}
            maps_cat = str(ev_meta.get("category") or "").strip()
            maps_addr = str(ev_meta.get("address") or "").strip()
            site_text = str(research.get("combined_text") or "").strip()
            ctype = (
                "distributor"
                if fit == "distributor_buyer"
                else (PDS.classify_company_type(site_text) if site_text else "masterbatch_or_compounder")
            )
            if not ctype or ctype == "unknown":
                ctype = "masterbatch_or_compounder"

            email = _pick_domain_email(list(research.get("emails") or []), domain)
            phone = _pick_phone(ident.get("phone"), list(research.get("phones") or []))
            linkedin_url = research.get("linkedin_url") or None

            has_mb = "maps_masterbatch_manufacturer" in maps_signals
            has_cmp = "maps_polymer_compounder" in maps_signals
            total_score = 68 if (has_mb or has_cmp) else 58
            if email or phone:
                total_score = min(80, total_score + 6)
            review_prio = 72 if (has_mb or has_cmp) else 62
            review_tier = "high" if review_prio >= 70 else "medium"

            desc_parts = [
                f"【Google Maps 独立采集】国家：{target_country} | 窄词：{query_used}",
                f"Google Maps 分类：{maps_cat or 'Plastic/Polymer Manufacturer'}",
            ]
            if maps_addr:
                desc_parts.append(f"地址：{maps_addr}")
            if site_text:
                desc_parts.append(f"官网摘要：{site_text[:500]}")
            description = "\n".join(desc_parts)[:1200]

            pending_inserts.append({
                "company_name": company_name,
                "normalized_name": dedup.get("normalized_name") or re.sub(r"\s+", " ", company_name.lower()).strip(),
                "website": website,
                "domain": domain,
                "company_type": ctype,
                "buyer_fit": fit,
                "buyer_fit_reason": str(role.get("reason") or f"Google Maps 窄词独立采集（{target_country}）"),
                "buyer_fit_signals": ["source:google_maps_independent", *maps_signals[:5], site_note],
                "review_priority": review_prio,
                "review_tier": review_tier,
                "review_priority_reason": f"Google Maps 独立通道命中（{target_country}，{provider_used}）",
                "description": description,
                "email": email,
                "phone": phone,
                "linkedin_url": linkedin_url,
                "total_score": total_score,
                "evidence_meta": {
                    "channel": CREATED_BY,
                    "source_id": source_id,
                    "provider": provider_used,
                    "query": query_used,
                    "country": target_country,
                    "category": maps_cat,
                    "address": maps_addr,
                    "site_check": site_note,
                },
                "research": research,
            })

        def _alloc_id(gen: IdGen) -> str:
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    conn.execute("SAVEPOINT sp_gmaps_id")
                    val = gen.next()
                    conn.execute("RELEASE SAVEPOINT sp_gmaps_id")
                    return val
                except Exception as exc:
                    last_exc = exc
                    try:
                        conn.execute("ROLLBACK TO SAVEPOINT sp_gmaps_id")
                        conn.execute("RELEASE SAVEPOINT sp_gmaps_id")
                    except Exception:
                        pass
                    is_lock = "lock" in type(exc).__name__.lower() or "lock timeout" in str(exc).lower()
                    if not is_lock or attempt >= 2:
                        raise
                    _warn_throttled("pg_id_lock", "Google Maps ID allocation lock retry %d: %s", attempt + 1, type(exc).__name__)
                    time.sleep(1.5 * (attempt + 1))
            raise last_exc or RuntimeError("id_allocation_failed")

        cand_gen = IdGen(conn, "prospect_candidates", "PRO")
        ev_gen = IdGen(conn, "prospect_evidence", "PEV")
        match_gen = IdGen(conn, "prospect_product_matches", "PMT")
        run_gen = IdGen(conn, "discovery_runs", "DRN")
        run_id = _alloc_id(run_gen)
        for item in pending_inserts:
            item["evidence_meta"]["run_id"] = run_id

        completed = now_str()
        funnel_stats = {
            "channel": CREATED_BY,
            "provider": provider_used,
            "query": query_used,
            "scanned_places": scanned_count,
            "provider_filtered": provider_filtered,
            "deduped": deduped_count,
            "website_rejected": website_rejected_count,
            "new_candidates": len(pending_inserts),
        }
        # Insert an atomic COMPLETED audit run row (never 'pending'/'running', so zero interference with daily_acquisition)
        conn.execute(
            """INSERT INTO discovery_runs
               (id, product_scope, country_scope, created_by, status,
                started_at, completed_at, found_companies, new_candidates, qualified_candidates,
                queries_json, intent_stats_json, funnel_stats_json, progress_json)
               VALUES(?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, '{}', ?, ?)""",
            (
                run_id,
                json.dumps(["AO-1010", "UV-326", "HALS-944", "FR"], ensure_ascii=False),
                json.dumps([target_country], ensure_ascii=False),
                CREATED_BY,
                started,
                completed,
                scanned_count,
                len(pending_inserts),
                sum(1 for x in pending_inserts if int(x["total_score"]) >= 60),
                json.dumps([{"query": query_used, "query_type": "google_maps_narrow", "country": target_country}], ensure_ascii=False),
                json.dumps(funnel_stats, ensure_ascii=False),
                json.dumps({
                    "channel": CREATED_BY,
                    "source_id": source_id,
                    "provider": provider_used,
                    "scan_cursor": report.get("scan_cursor"),
                }, ensure_ascii=False),
            ),
        )

        for item in pending_inserts:
            cid = _alloc_id(cand_gen)
            conn.execute(
                """INSERT INTO prospect_candidates (
                       id, discovery_run_id, company_name, normalized_name,
                       country, target_country, country_validation_status,
                       country_validation_reason, country_validation_signals_json,
                       website, domain, company_type, buyer_fit, buyer_fit_reason,
                       buyer_fit_signals_json, review_priority, review_tier,
                       review_priority_reason, description, email, phone, linkedin_url,
                       contact_research_status, contact_research_attempts,
                       discovery_status, total_score, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'not_started',0,'discovered',?,?,?)""",
                (
                    cid,
                    run_id,
                    item["company_name"],
                    item["normalized_name"],
                    target_country,
                    target_country,
                    "confirmed",
                    f"Google Maps 实景地址定位（{target_country}）",
                    json.dumps([f"google_maps_country:{target_country}", f"source:{source_id}"], ensure_ascii=False),
                    item["website"],
                    item["domain"],
                    item["company_type"],
                    item["buyer_fit"],
                    item["buyer_fit_reason"],
                    json.dumps(item["buyer_fit_signals"], ensure_ascii=False),
                    item["review_priority"],
                    item["review_tier"],
                    item["review_priority_reason"],
                    item["description"],
                    item["email"],
                    item["phone"],
                    item["linkedin_url"],
                    item["total_score"],
                    completed,
                    completed,
                ),
            )
            conn.execute(
                """INSERT INTO prospect_evidence (
                       id, candidate_id, product_code, evidence_type, source_url,
                       source_title, raw_text, confidence, metadata_json,
                       provenance, observed_at, created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    _alloc_id(ev_gen),
                    cid,
                    None,
                    "google_maps_places",
                    item["website"],
                    f"Google Maps Independent: {item['company_name']}",
                    item["description"],
                    0.82,
                    json.dumps(item["evidence_meta"], ensure_ascii=False),
                    CREATED_BY,
                    completed,
                    completed,
                ),
            )
            _persist_website_research_artifacts(
                conn,
                alloc_id_fn=_alloc_id,
                ev_gen=ev_gen,
                match_gen=match_gen,
                candidate_id=cid,
                research=item.get("research") or {},
                run_id=run_id,
                observed_at=completed,
                provenance=CREATED_BY,
            )
            created_items.append({
                "id": cid,
                "company_name": item["company_name"],
                "domain": item["domain"],
                "country": target_country,
                "buyer_fit": item["buyer_fit"],
                "total_score": item["total_score"],
                "email": item["email"],
                "phone": item["phone"],
            })

        # Update compact persisted ledger
        state["total_runs"] = int(state.get("total_runs") or 0) + 1
        state["total_scanned"] = int(state.get("total_scanned") or 0) + scanned_count
        state["total_created"] = int(state.get("total_created") or 0) + len(created_items)
        state["total_deduped"] = int(state.get("total_deduped") or 0) + deduped_count
        state["total_filtered"] = int(state.get("total_filtered") or 0) + provider_filtered + website_rejected_count
        state["last_run_at"] = completed
        state["last_country"] = target_country
        state["last_error"] = None
        recent = list(state.get("recent_runs") or [])
        recent.insert(0, {
            "run_id": run_id,
            "at": completed,
            "country": target_country,
            "provider": provider_used,
            "query": query_used[:80],
            "scanned": scanned_count,
            "created": len(created_items),
            "deduped": deduped_count,
            "filtered": provider_filtered + website_rejected_count,
        })
        state["recent_runs"] = recent[:15]
        save_persisted_state(conn, state)
        conn.commit()

        _set_runtime(
            running=False,
            last_action="completed",
            last_country=target_country,
            last_run_id=run_id,
            last_created=len(created_items),
            last_error=None,
            ticks_executed=int(_runtime_state["ticks_executed"]) + 1,
        )
        return {
            "ok": True,
            "run_id": run_id,
            "channel": CREATED_BY,
            "country": target_country,
            "provider": provider_used,
            "query": query_used,
            "scanned": scanned_count,
            "created": len(created_items),
            "deduped": deduped_count,
            "filtered": provider_filtered + website_rejected_count,
            "items": created_items,
            "next_cursor": report.get("scan_cursor"),
        }
    except Exception as exc:
        if own_conn and conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        err = f"{type(exc).__name__}: {exc}"[:240]
        _warn_throttled("run_once_err", "Independent Google Maps acquisition tick failed: %s", err)
        _set_runtime(
            running=False,
            last_action="error",
            last_error=err,
            ticks_executed=int(_runtime_state["ticks_executed"]) + 1,
            ticks_errored=int(_runtime_state["ticks_errored"]) + 1,
        )
        raise
    finally:
        if own_conn and conn is not None:
            conn.close()
        _run_lock.release()


def _loop() -> None:
    import release_drain as DRAIN

    if _stop.wait(_INITIAL_DELAY_SECONDS):
        return
    while not _stop.is_set():
        _wake.clear()
        try:
            if DRAIN.bg_holding("crm"):
                _set_runtime(last_action="release_drain", last_tick_at=now_str())
            elif not RUNTIME_CONTROL.automation_enabled():
                _set_runtime(last_action="crm_paused", last_tick_at=now_str())
            else:
                with DRAIN.bg_admission("crm", label="lanjing_maps_acquisition") as allowed:
                    if allowed:
                        run_once(respect_pause=True)
                    else:
                        _set_runtime(last_action="release_drain", last_tick_at=now_str())
        except Exception as exc:
            _warn_throttled("loop_err", "Google Maps background worker error: %s: %s", type(exc).__name__, exc)
        # Wait until next scheduled tick or explicit wake/stop
        if _stop.is_set():
            break
        _wake.wait(_INTERVAL_SECONDS)


def start() -> bool:
    global _thread
    if not _ENABLED:
        _set_runtime(enabled=False, last_action="disabled_by_env")
        return False
    if _thread is not None and _thread.is_alive():
        return True
    _stop.clear()
    _wake.clear()
    _thread = threading.Thread(target=_loop, name="lanjing-maps-acquisition", daemon=True)
    _thread.start()
    _set_runtime(enabled=True, last_action="started")
    return True


def stop() -> None:
    global _thread
    _stop.set()
    _wake.set()
    t = _thread
    if t is not None and t.is_alive():
        t.join(timeout=3.0)
    _thread = None


def status(conn=None) -> dict[str, Any]:
    """Read-only combined worker + persisted cursor/yield + shared quota snapshot."""
    with _state_lock:
        rt = dict(_runtime_state)
    rt["thread_alive"] = bool(_thread is not None and _thread.is_alive())
    persisted: dict[str, Any] | None = None
    own_conn = conn is None
    try:
        if own_conn:
            conn = get_conn()
        persisted = load_persisted_state(conn)
    except Exception as exc:
        _warn_throttled("status_read", "Failed reading persisted Google Maps worker state: %s", type(exc).__name__)
    finally:
        if own_conn and conn is not None:
            conn.close()
    return {
        "worker": rt,
        "persisted": persisted,
        "provider": PLANJING_MAPS.public_stats(),
        "isolated_from_exhibition_discovery": True,
        "priority_markets": list(PRIORITY_MARKET_ORDER),
    }


def health_summary() -> dict[str, Any]:
    """Compact path/secret-free summary for /api/health."""
    with _state_lock:
        rt = dict(_runtime_state)
    rt["thread_alive"] = bool(_thread is not None and _thread.is_alive())
    return {
        **PLANJING_MAPS.public_stats(),
        "mode": "independent_background_worker",
        "isolated_from_exhibition_discovery": True,
        "worker": rt,
    }
