"""Origin-channel provenance and chronological promotion ledger for Prospect Discovery.

Preserves the exact upstream acquisition channel (Google Maps, Exhibition,
Association, Public Directory, Trade Directory, Hunter Discover AI, Web Search)
for EVERY candidate promoted into formal CRM `customers`, without mutating
`customers.source_primary='Prospect Discovery'` (which downstream indexes and
research pipelines rely on).

Storage design (zero new DDL required; works identically on SQLite & PostgreSQL):
1. Enriches `customers.sources` JSON with structured `origin_channel`,
   `origin_label`, `source_id`, `discovery_run_id`, and `promoted_at`.
2. Writes an immutable `change_log` record with `entity='prospect_promotion_ledger'`,
   `entity_id=customer_id`, `field='promoted_origin'`, `old_val=candidate_id`,
   `new_val=<compact structured JSON>`, `changed_at=promoted_at`.
3. Provides chronological query (`ASC`/`DESC`), channel/date/country filtering,
   downstream outbound/reply ROI aggregation, and idempotent historical backfill.
"""
from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from typing import Any

from db import now_str
import services as SV

VERSION = "prospect-promotion-ledger-v1"
LEDGER_ENTITY = "prospect_promotion_ledger"
LEDGER_FIELD = "promoted_origin"

logger = logging.getLogger(__name__)

CHANNEL_LABELS: dict[str, str] = {
    "google_maps": "Google Maps 独立采集",
    "exhibition": "展会名录",
    "association": "行业协会名录",
    "public_directory": "公共行业目录",
    "trade_directory": "贸易/商会名录",
    "hunter_discover_ai": "Hunter Discover AI",
    "web_search": "全网自动搜索",
    "other_discovery": "其他潜客发现",
}

# Priority order when a candidate has multiple evidence rows
_EVIDENCE_TYPE_TO_CHANNEL: tuple[tuple[str, str], ...] = (
    ("google_maps_places", "google_maps"),
    ("exhibition_directory", "exhibition"),
    ("association_directory", "association"),
    ("public_directory", "public_directory"),
    ("trade_directory", "trade_directory"),
    ("trade_council_directory", "trade_directory"),
    ("hunter_discover_ai", "hunter_discover_ai"),
    ("web_search_result", "web_search"),
)


def _safe_json(raw: Any, default: Any):
    if isinstance(raw, type(default)):
        return raw
    try:
        parsed = json.loads(raw or "")
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def channel_label(channel: str | None) -> str:
    code = str(channel or "").strip().lower()
    return CHANNEL_LABELS.get(code, CHANNEL_LABELS["other_discovery"])


def resolve_candidate_origin(
    conn,
    candidate_id: str,
    *,
    candidate: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministically resolve the original acquisition channel for a prospect candidate."""
    cand = dict(candidate) if candidate is not None else None
    if cand is None and candidate_id:
        row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
        cand = dict(row) if row else {}
    cand = cand or {}

    evs = list(evidence) if evidence is not None else None
    if evs is None and candidate_id:
        evs = [
            dict(r)
            for r in conn.execute(
                """SELECT evidence_type, provenance, source_url, source_title, metadata_json, raw_text
                   FROM prospect_evidence
                   WHERE candidate_id=?
                   ORDER BY created_at ASC, id ASC""",
                (candidate_id,),
            ).fetchall()
        ]
    evs = evs or []

    run_id = str(cand.get("discovery_run_id") or "").strip() or None
    run_created_by = ""
    run_progress: dict[str, Any] = {}
    if run_id:
        rrow = conn.execute(
            "SELECT created_by, progress_json FROM discovery_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if rrow:
            run_created_by = str(rrow["created_by"] or "").strip().lower()
            run_progress = _safe_json(rrow["progress_json"], {})

    origin_channel = ""
    source_id: str | None = None
    source_name: str | None = None
    provider: str | None = None
    query: str | None = None

    # 1) Check explicit evidence_type / metadata (most authoritative per-candidate provenance)
    ev_by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in evs:
        et = str(ev.get("evidence_type") or "").strip().lower()
        if et:
            ev_by_type[et].append(ev)

    for ev_type, chan in _EVIDENCE_TYPE_TO_CHANNEL:
        matched = ev_by_type.get(ev_type)
        if not matched:
            continue
        origin_channel = chan
        first = matched[0]
        meta = _safe_json(first.get("metadata_json"), {})
        raw_obj = _safe_json(first.get("raw_text"), {})
        source_id = (
            str(meta.get("source_id") or raw_obj.get("source_id") or "").strip() or None
        )
        source_name = (
            str(meta.get("source_name") or raw_obj.get("source_name") or "").strip() or None
        )
        provider = (
            str(meta.get("provider") or first.get("provenance") or "").strip() or None
        )
        query = str(meta.get("query") or raw_obj.get("query") or "").strip()[:160] or None
        # Distinguish SRC-LANJING-MAPS-* if any legacy row was tagged public_directory
        if source_id and source_id.startswith("SRC-LANJING-MAPS-"):
            origin_channel = "google_maps"
        break

    # 2) Fallback to discovery_runs.created_by
    if not origin_channel:
        if run_created_by == "google_maps_independent":
            origin_channel = "google_maps"
            source_id = str(run_progress.get("source_id") or "").strip() or None
            provider = str(run_progress.get("provider") or "").strip() or None
        elif run_created_by == "hunter_discover_ai":
            origin_channel = "hunter_discover_ai"
            provider = "hunter_discover_ai"

    # 3) Fallback to buyer_fit_signals_json / description tags
    if not origin_channel:
        signals = _safe_json(cand.get("buyer_fit_signals_json"), [])
        sig_set = {str(s).strip().lower() for s in signals}
        desc = str(cand.get("description") or "")
        if "source:google_maps_independent" in sig_set or "Google Maps 独立采集" in desc:
            origin_channel = "google_maps"
        elif "source:hunter_discover_ai" in sig_set or "Hunter Discover AI" in desc:
            origin_channel = "hunter_discover_ai"
        elif run_created_by in {"daily_acquisition", "manual_api"}:
            origin_channel = "web_search"
        else:
            origin_channel = "other_discovery"

    if not source_name and source_id:
        try:
            srow = conn.execute(
                "SELECT source_name FROM discovery_source_registry WHERE id=?",
                (source_id,),
            ).fetchone()
            if srow and srow["source_name"]:
                source_name = str(srow["source_name"]).strip()
        except Exception as exc:
            logger.warning("lookup source_name for %s failed: %s", source_id, type(exc).__name__)

    return {
        "origin_channel": origin_channel,
        "origin_label": channel_label(origin_channel),
        "source_id": source_id,
        "source_name": source_name,
        "provider": provider,
        "query": query,
        "discovery_run_id": run_id,
        "candidate_id": candidate_id or None,
    }


def enrich_customer_sources_json(
    existing_raw: str | None,
    *,
    candidate_id: str,
    origin: dict[str, Any],
    promoted_at: str,
) -> str:
    """Attach structured origin fields to the customer's `sources` JSON list."""
    items = _safe_json(existing_raw, [])
    if not isinstance(items, list):
        items = []
    updated = False
    for entry in items:
        if isinstance(entry, dict) and (
            entry.get("ref") == candidate_id or entry.get("file") == "Prospect Discovery"
        ):
            entry["file"] = entry.get("file") or "Prospect Discovery"
            entry["ref"] = entry.get("ref") or candidate_id
            entry["origin_channel"] = origin["origin_channel"]
            entry["origin_label"] = origin["origin_label"]
            if origin.get("source_id"):
                entry["source_id"] = origin["source_id"]
            if origin.get("discovery_run_id"):
                entry["discovery_run_id"] = origin["discovery_run_id"]
            entry["promoted_at"] = entry.get("promoted_at") or promoted_at
            updated = True
            break
    if not updated:
        new_entry: dict[str, Any] = {
            "file": "Prospect Discovery",
            "ref": candidate_id,
            "origin_channel": origin["origin_channel"],
            "origin_label": origin["origin_label"],
            "promoted_at": promoted_at,
        }
        if origin.get("source_id"):
            new_entry["source_id"] = origin["source_id"]
        if origin.get("discovery_run_id"):
            new_entry["discovery_run_id"] = origin["discovery_run_id"]
        items.append(new_entry)
    return json.dumps(items, ensure_ascii=False)


def record_promotion_ledger(
    conn,
    *,
    customer_id: str,
    candidate_id: str,
    company_name: str,
    domain: str | None,
    country: str | None,
    score: int,
    origin: dict[str, Any],
    promoted_at: str | None = None,
    actor: str = "web",
    promotion_mode: str = "standard",
    write_row=None,
) -> dict[str, Any]:
    """Persist structured origin tag on `customers.sources` + immutable chronological `change_log` row."""
    ts = promoted_at or now_str()
    crow = conn.execute("SELECT sources FROM customers WHERE id=?", (customer_id,)).fetchone()
    old_sources = crow["sources"] if crow else None
    new_sources = enrich_customer_sources_json(
        old_sources,
        candidate_id=candidate_id,
        origin=origin,
        promoted_at=ts,
    )
    conn.execute(
        "UPDATE customers SET sources=? WHERE id=?",
        (new_sources, customer_id),
    )

    payload = {
        "v": 1,
        "promoted_at": ts,
        "customer_id": customer_id,
        "candidate_id": candidate_id,
        "company_name": str(company_name or "")[:160],
        "domain": str(domain or "") or None,
        "country": str(country or "") or None,
        "score": int(score or 0),
        "origin_channel": origin["origin_channel"],
        "origin_label": origin["origin_label"],
        "source_id": origin.get("source_id"),
        "source_name": origin.get("source_name"),
        "provider": origin.get("provider"),
        "query": origin.get("query"),
        "discovery_run_id": origin.get("discovery_run_id"),
        "promotion_mode": promotion_mode,
        "actor": actor,
    }
    reason = f"潜客晋升来源归档：{origin['origin_label']} ({origin['origin_channel']}) / {candidate_id}"
    if write_row is not None:
        SV.log_change(
            conn,
            LEDGER_ENTITY,
            customer_id,
            LEDGER_FIELD,
            candidate_id,
            json.dumps(payload, ensure_ascii=False),
            reason=reason,
            actor=actor,
            write_row=write_row,
        )
    else:
        conn.execute(
            """INSERT INTO change_log
               (entity, entity_id, field, old_value, new_value, reason, actor, changed_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                LEDGER_ENTITY,
                customer_id,
                LEDGER_FIELD,
                candidate_id,
                json.dumps(payload, ensure_ascii=False),
                reason,
                actor,
                ts,
            ),
        )
    return payload


def backfill_historical_promotions(conn, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently backfill origin channel tags + chronological ledger rows for past promotions."""
    existing_ledger = {
        str(r["entity_id"])
        for r in conn.execute(
            "SELECT entity_id FROM change_log WHERE entity=? AND field=?",
            (LEDGER_ENTITY, LEDGER_FIELD),
        ).fetchall()
    }
    rows = conn.execute(
        """SELECT c.id AS customer_id, c.name, c.domain, c.country, c.score,
                  c.source_ref, c.sources, c.created_at,
                  p.id AS cand_id, p.discovery_run_id, p.description, p.buyer_fit_signals_json
           FROM customers c
           LEFT JOIN prospect_candidates p
             ON p.id = c.source_ref OR p.crm_customer_id = c.id
           WHERE c.source_primary = 'Prospect Discovery'
           ORDER BY c.created_at ASC, c.id ASC"""
    ).fetchall()

    seen_customers: set[str] = set()
    by_channel: Counter[str] = Counter()
    backfilled = 0
    already_present = 0

    for row in rows:
        cid = str(row["customer_id"])
        if cid in seen_customers:
            continue
        seen_customers.add(cid)
        if cid in existing_ledger:
            already_present += 1
            continue

        cand_id = str(row["cand_id"] or row["source_ref"] or "").strip()
        cand_dict = {
            "id": cand_id,
            "discovery_run_id": row["discovery_run_id"],
            "description": row["description"],
            "buyer_fit_signals_json": row["buyer_fit_signals_json"],
        }
        origin = resolve_candidate_origin(conn, cand_id, candidate=cand_dict)
        by_channel[origin["origin_channel"]] += 1
        promoted_at = str(row["created_at"] or now_str())

        if not dry_run:
            record_promotion_ledger(
                conn,
                customer_id=cid,
                candidate_id=cand_id or cid,
                company_name=str(row["name"] or ""),
                domain=row["domain"],
                country=row["country"],
                score=int(row["score"] or 0),
                origin=origin,
                promoted_at=promoted_at,
                actor="historical_backfill",
                promotion_mode="historical_backfill",
            )
        backfilled += 1

    if not dry_run and backfilled > 0:
        conn.commit()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "total_promoted_customers": len(seen_customers),
        "backfilled": backfilled,
        "already_present": already_present,
        "backfilled_by_channel": dict(by_channel),
    }


def query_promotion_ledger(
    conn,
    *,
    order: str = "desc",
    origin_channel: str | None = None,
    country: str | None = None,
    owner_user_id: str | None = None,
    redact_other_owner_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Query promoted companies strictly chronologically with source-channel breakdown & funnel ROI.

    When `redact_other_owner_id` is set (non-admin employee shared discovery view),
    all company-shared promotion provenance (company, domain, country, origin channel,
    candidate_id, discovery_run_id, promoted_at) remains visible, while another
    employee's private `customer_id`, `owner_user_id`, and private send/reply counts
    are strictly redacted.
    """
    order_dir = "ASC" if str(order or "").strip().lower() == "asc" else "DESC"
    chan_filter = str(origin_channel or "").strip().lower() or None
    country_filter = str(country or "").strip().lower() or None
    owner_filter = str(owner_user_id or "").strip() or None
    viewer_id = str(redact_other_owner_id or "").strip() or None
    d_from = str(date_from or "").strip()[:10] or None
    d_to = str(date_to or "").strip()[:10] or None
    q_low = str(q or "").strip().lower() or None
    cap = max(1, min(int(limit or 100), 500))
    skip = max(0, int(offset or 0))

    # Read recorded ledger rows keyed by customer_id (latest entry wins if ever amended)
    ledger_by_customer: dict[str, dict[str, Any]] = {}
    for lrow in conn.execute(
        """SELECT entity_id, old_value, new_value, actor, changed_at
           FROM change_log
           WHERE entity=? AND field=?
           ORDER BY changed_at ASC, id ASC""",
        (LEDGER_ENTITY, LEDGER_FIELD),
    ).fetchall():
        parsed = _safe_json(lrow["new_value"], {})
        if isinstance(parsed, dict):
            parsed.setdefault("promoted_at", str(lrow["changed_at"] or ""))
            parsed.setdefault("actor", str(lrow["actor"] or ""))
            parsed.setdefault("candidate_id", str(lrow["old_value"] or ""))
            ledger_by_customer[str(lrow["entity_id"])] = parsed

    # Pull all promoted customers + downstream outbound/inbound progress for ROI visibility
    cust_rows = conn.execute(
        f"""SELECT c.id AS customer_id, c.name, c.domain, c.country, c.status,
                   c.owner_user_id, c.score, c.source_ref, c.sources, c.created_at,
                   c.first_touch_at, c.last_touch_at, c.excluded,
                   (SELECT COUNT(*) FROM email_outbox m
                     WHERE m.customer_id = c.id AND m.sent_at IS NOT NULL) AS sent_emails,
                   (SELECT COUNT(*) FROM events e
                     WHERE e.customer_id = c.id AND e.direction = 'in') AS inbound_events
            FROM customers c
            WHERE c.source_primary = 'Prospect Discovery'
              AND COALESCE(c.merged_into, '') = ''
            ORDER BY c.created_at {order_dir}, c.id {order_dir}"""
    ).fetchall()

    all_records: list[dict[str, Any]] = []
    for row in cust_rows:
        cid = str(row["customer_id"])
        rec = ledger_by_customer.get(cid)
        if rec:
            origin_ch = str(rec.get("origin_channel") or "other_discovery").strip().lower()
            origin_lbl = str(rec.get("origin_label") or channel_label(origin_ch))
            cand_id = str(rec.get("candidate_id") or row["source_ref"] or "").strip() or None
            source_id = rec.get("source_id")
            source_name = rec.get("source_name")
            provider = rec.get("provider")
            query_txt = rec.get("query")
            run_id = rec.get("discovery_run_id")
            promoted_at = str(rec.get("promoted_at") or row["created_at"] or "")
            actor = rec.get("actor")
            mode = rec.get("promotion_mode") or "standard"
        else:
            # Graceful live fallback if a customer was promoted before backfill ran
            cand_id = str(row["source_ref"] or "").strip() or None
            origin = resolve_candidate_origin(conn, cand_id or "")
            origin_ch = origin["origin_channel"]
            origin_lbl = origin["origin_label"]
            source_id = origin.get("source_id")
            source_name = origin.get("source_name")
            provider = origin.get("provider")
            query_txt = origin.get("query")
            run_id = origin.get("discovery_run_id")
            promoted_at = str(row["created_at"] or "")
            actor = None
            mode = "derived_live"

        item = {
            "promoted_at": promoted_at,
            "customer_id": cid,
            "company_name": str(row["name"] or ""),
            "domain": row["domain"],
            "country": row["country"],
            "owner_user_id": row["owner_user_id"],
            "customer_status": row["status"],
            "excluded": bool(row["excluded"]),
            "score": int(row["score"] or 0),
            "candidate_id": cand_id,
            "discovery_run_id": run_id,
            "origin_channel": origin_ch,
            "origin_label": origin_lbl,
            "source_id": source_id,
            "source_name": source_name,
            "provider": provider,
            "query": query_txt,
            "promotion_mode": mode,
            "actor": actor,
            "sent_emails": int(row["sent_emails"] or 0),
            "inbound_events": int(row["inbound_events"] or 0),
            "first_touch_at": row["first_touch_at"],
            "last_touch_at": row["last_touch_at"],
        }
        all_records.append(item)

    # Sort strictly by promoted_at then customer_id
    all_records.sort(
        key=lambda x: (str(x.get("promoted_at") or ""), str(x.get("customer_id") or "")),
        reverse=(order_dir == "DESC"),
    )

    # Apply filters
    filtered: list[dict[str, Any]] = []
    for item in all_records:
        if owner_filter and str(item.get("owner_user_id") or "").strip() != owner_filter:
            continue
        if chan_filter and item["origin_channel"] != chan_filter:
            continue
        if country_filter and str(item.get("country") or "").strip().lower() != country_filter:
            continue
        day_part = str(item.get("promoted_at") or "")[:10]
        if d_from and day_part and day_part < d_from:
            continue
        if d_to and day_part and day_part > d_to:
            continue
        if q_low:
            hay = " ".join(
                str(x or "").lower()
                for x in (
                    item["customer_id"],
                    item["candidate_id"],
                    item["company_name"],
                    item["domain"],
                    item["country"],
                    item["origin_channel"],
                    item["origin_label"],
                    item["source_id"],
                )
            )
            if q_low not in hay:
                continue
        filtered.append(item)

    # Compute candidate-pool counts per channel so channels with 0 promotions yet
    # (e.g. Google Maps newly launched, Hunter AI, Exhibition) remain visible in summary cards.
    pool_by_channel: dict[str, int] = defaultdict(int)
    try:
        ev_map = dict(_EVIDENCE_TYPE_TO_CHANNEL)
        cand_channel: dict[str, str] = {}
        prio_rank = {et: idx for idx, (et, _ch) in enumerate(_EVIDENCE_TYPE_TO_CHANNEL)}
        cand_best_rank: dict[str, int] = {}
        for erow in conn.execute(
            """SELECT candidate_id, evidence_type
               FROM prospect_evidence
               WHERE evidence_type IN (
                 'google_maps_places','exhibition_directory','association_directory',
                 'public_directory','trade_directory','trade_council_directory',
                 'hunter_discover_ai','web_search_result'
               )"""
        ).fetchall():
            cid_e = str(erow["candidate_id"] or "")
            et_e = str(erow["evidence_type"] or "").strip().lower()
            if not cid_e or et_e not in prio_rank:
                continue
            r = prio_rank[et_e]
            if cid_e not in cand_best_rank or r < cand_best_rank[cid_e]:
                cand_best_rank[cid_e] = r
                cand_channel[cid_e] = ev_map[et_e]
        for ch_val in cand_channel.values():
            pool_by_channel[ch_val] += 1
    except Exception as exc:
        logger.warning("pool_by_channel query failed: %s", type(exc).__name__)

    # Build summary stats over the filtered set (redact private send/reply totals in shared employee view)
    by_channel: dict[str, dict[str, Any]] = {}
    for ch_code in ("google_maps", "exhibition", "association", "public_directory", "trade_directory", "hunter_discover_ai", "web_search"):
        if pool_by_channel.get(ch_code, 0) > 0 or ch_code in {"google_maps", "exhibition", "association", "hunter_discover_ai", "web_search"}:
            by_channel[ch_code] = {
                "origin_channel": ch_code,
                "origin_label": channel_label(ch_code),
                "pool_candidates": int(pool_by_channel.get(ch_code, 0)),
                "promoted_count": 0,
                "sent_customers": 0,
                "replied_customers": 0,
            }
    by_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_country: Counter[str] = Counter()
    for item in filtered:
        ch = item["origin_channel"]
        bucket = by_channel.setdefault(
            ch,
            {
                "origin_channel": ch,
                "origin_label": channel_label(ch),
                "pool_candidates": int(pool_by_channel.get(ch, 0)),
                "promoted_count": 0,
                "sent_customers": 0,
                "replied_customers": 0,
            },
        )
        bucket["promoted_count"] += 1
        own_row = (viewer_id is None) or (str(item.get("owner_user_id") or "").strip() == viewer_id)
        if own_row and item["sent_emails"] > 0:
            bucket["sent_customers"] += 1
        if own_row and item["inbound_events"] > 0:
            bucket["replied_customers"] += 1
        ym = str(item.get("promoted_at") or "")[:7] or "unknown"
        by_month[ym][ch] += 1
        by_country[str(item.get("country") or "未标注")] += 1

    page_items = []
    for item in filtered[skip : skip + cap]:
        if viewer_id is not None and str(item.get("owner_user_id") or "").strip() != viewer_id:
            redacted = dict(item)
            redacted["customer_id"] = None
            redacted["owner_user_id"] = None
            redacted["owned_by_me"] = False
            redacted["customer_status"] = "已归属其他业务员"
            redacted["sent_emails"] = None
            redacted["inbound_events"] = None
            redacted["first_touch_at"] = None
            redacted["last_touch_at"] = None
            page_items.append(redacted)
        else:
            out_item = dict(item)
            out_item["owned_by_me"] = True
            page_items.append(out_item)

    channel_rows = sorted(
        by_channel.values(),
        key=lambda x: (-x["promoted_count"], -x["pool_candidates"], x["origin_channel"]),
    )
    month_rows = [
        {"month": ym, "total": sum(cnts.values()), "by_channel": dict(cnts)}
        for ym, cnts in sorted(by_month.items(), reverse=(order_dir == "DESC"))
    ]

    return {
        "version": VERSION,
        "order": order_dir.lower(),
        "total": len(filtered),
        "limit": cap,
        "offset": skip,
        "shared_redacted_view": bool(viewer_id),
        "summary": {
            "total_promoted": len(filtered),
            "by_channel": channel_rows,
            "by_month": month_rows,
            "top_countries": [{"country": k, "count": v} for k, v in by_country.most_common(15)],
        },
        "items": page_items,
    }
