"""Read-only Research Quality Monitoring & Weekly Audit Sampling Service.

Zero new DDL, zero natural-language log bloat, works identically on SQLite and PostgreSQL.
Computes 4 layers of background-research quality metrics with period-over-period comparison:
  1. Website capture & evidence coverage (website_page >=1 / >=2, https final URL rate, by channel)
  2. AI buyer triage accuracy (relevant_buyer / uncertain / nonbuyer, low-confidence rate, false positives)
  3. Contact & procurement research hit rate (named vs generic gateway, CRM procurement done rate by country/channel)
  4. Commercial lagging outcomes (hard bounce / QEV invalid / review-hold rate + 3-cohort reply comparison)
Plus deterministic red/yellow/green health alerts mapped to actionable quality-improvement levers,
and a stratified 20-company weekly audit sample generator.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from collections import Counter, defaultdict
from typing import Any

from db import now_str
import prospect_promotion_ledger_service as PROMO_LEDGER

VERSION = "research-quality-monitor-v1"
logger = logging.getLogger(__name__)

_DECISION_MAKER_ROLES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}
_GENERIC_LOCAL_PREFIXES = (
    "info", "contact", "kontakt", "hello", "office", "admin", "support",
    "service", "reception", "general", "mail", "enquiries", "enquiry",
    "inquiries", "inquiry", "sales", "ventas", "comercial", "commercial",
    "marketing", "export", "import", "order", "orders", "shop", "store",
    "hello", "hola", "ciao", "bonjour", "biuro", "post", "team",
)
_REAL_REPLY_EVENT_TYPES = ("客户回复", "询价", "报价", "样品", "inbound_reply")

# Red / Yellow thresholds (structured, numeric, company-neutral)
THRESHOLDS = {
    "website_page_1plus_rate": {"yellow_below": 70.0, "red_below": 50.0},
    "triage_uncertain_rate": {"yellow_above": 20.0, "red_above": 30.0},
    "triage_low_conf_rate": {"yellow_above": 25.0, "red_above": 35.0},
    "procurement_hit_rate": {"yellow_below": 18.0, "red_below": 10.0},
    "procurement_deferred_rate": {"yellow_above": 20.0, "red_above": 30.0},
    "promoted_bounce_rate": {"yellow_above": 8.0, "red_above": 15.0},
    "channel_nonbuyer_rate": {"yellow_above": 35.0, "min_sample": 5},
}


def _safe_json(raw: Any, default: Any):
    if isinstance(raw, type(default)):
        return raw
    try:
        parsed = json.loads(raw or "")
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _pct(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(100.0 * float(num) / float(den), 1)


def _delta_pp(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev is None:
        return None
    return round(cur - prev, 1)


def _parse_as_of(as_of: str | None) -> dt.datetime:
    raw = str(as_of or now_str()).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    return dt.datetime.now()


def _fmt_ts(val: dt.datetime) -> str:
    return val.strftime("%Y-%m-%d %H:%M:%S")


def _is_generic_email(email: str | None) -> bool:
    em = str(email or "").strip().lower()
    if "@" not in em:
        return True
    local = em.partition("@")[0].strip()
    if not local:
        return True
    return local in _GENERIC_LOCAL_PREFIXES or any(local.startswith(p + ".") or local.startswith(p + "_") or local.startswith(p + "-") for p in ("info", "contact", "sales", "support", "office", "admin"))


def _classify_channels_for_candidates(conn, candidate_ids: list[str]) -> dict[str, str]:
    """Batch-map candidate_id -> canonical origin_channel code."""
    if not candidate_ids:
        return {}
    out: dict[str, str] = {}
    priority = {
        "google_maps_places": (0, "google_maps"),
        "brand_stockists": (1, "brand_stockists"),
        "exhibition_directory": (2, "exhibition"),
        "exhibition": (2, "exhibition"),
        "association_directory": (3, "association"),
        "association": (3, "association"),
        "public_directory": (4, "public_directory"),
        "trade_directory": (5, "trade_directory"),
        "trade_council_directory": (5, "trade_directory"),
        "hunter_discover_ai": (6, "hunter_discover_ai"),
        "web_search_result": (7, "web_search"),
    }
    best_rank: dict[str, int] = {}
    # Query in chunks of 400 to stay comfortably under bind limits
    for idx in range(0, len(candidate_ids), 400):
        chunk = candidate_ids[idx : idx + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""SELECT candidate_id, evidence_type
                FROM prospect_evidence
                WHERE candidate_id IN ({ph})""",
            tuple(chunk),
        ).fetchall()
        for r in rows:
            cid = str(r["candidate_id"])
            et = str(r["evidence_type"] or "").strip().lower()
            mapped = priority.get(et)
            if not mapped:
                continue
            rk, code = mapped
            if cid not in best_rank or rk < best_rank[cid]:
                best_rank[cid] = rk
                out[cid] = code
    for cid in candidate_ids:
        out.setdefault(cid, "other_discovery")
    return out


def _customer_origin_channel(customer_row: dict[str, Any], cand_channel_map: dict[str, str]) -> str:
    sources = _safe_json(customer_row.get("sources"), {})
    if isinstance(sources, dict) and sources.get("origin_channel"):
        return str(sources["origin_channel"]).strip().lower()
    src_ref = str(customer_row.get("source_ref") or "").strip()
    if src_ref and src_ref in cand_channel_map:
        return cand_channel_map[src_ref]
    return "other_discovery"


def _compute_website_coverage(conn, start_ts: str, end_ts: str) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT id, website, country, discovery_status
           FROM prospect_candidates
           WHERE created_at >= ? AND created_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    cands = [dict(r) for r in rows]
    cids = [str(c["id"]) for c in cands]
    total = len(cands)
    if total == 0:
        return {
            "total_candidates": 0,
            "with_1plus_pages": 0,
            "with_2plus_pages": 0,
            "https_count": 0,
            "page_1plus_rate": None,
            "page_2plus_rate": None,
            "https_rate": None,
            "by_channel": [],
        }

    wp_counts: Counter[str] = Counter()
    wp_https: set[str] = set()
    for idx in range(0, len(cids), 400):
        chunk = cids[idx : idx + 400]
        ph = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""SELECT candidate_id, source_url
                FROM prospect_evidence
                WHERE candidate_id IN ({ph}) AND evidence_type='website_page'""",
            tuple(chunk),
        ).fetchall():
            cid = str(r["candidate_id"])
            wp_counts[cid] += 1
            if str(r["source_url"] or "").strip().lower().startswith("https://"):
                wp_https.add(cid)

    ch_map = _classify_channels_for_candidates(conn, cids)
    with_1 = 0
    with_2 = 0
    https_n = 0
    ch_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "wp1": 0, "wp2": 0, "https": 0})
    for c in cands:
        cid = str(c["id"])
        ch = ch_map.get(cid, "other_discovery")
        st = ch_stats[ch]
        st["total"] += 1
        n_pages = wp_counts.get(cid, 0)
        if n_pages >= 1:
            with_1 += 1
            st["wp1"] += 1
        if n_pages >= 2:
            with_2 += 1
            st["wp2"] += 1
        web = str(c.get("website") or "").strip().lower()
        if web.startswith("https://") or cid in wp_https:
            https_n += 1
            st["https"] += 1

    by_channel = [
        {
            "channel": ch,
            "label": PROMO_LEDGER.channel_label(ch),
            "total": st["total"],
            "with_1plus_pages": st["wp1"],
            "with_2plus_pages": st["wp2"],
            "page_1plus_rate": _pct(st["wp1"], st["total"]),
            "page_2plus_rate": _pct(st["wp2"], st["total"]),
            "https_rate": _pct(st["https"], st["total"]),
        }
        for ch, st in sorted(ch_stats.items(), key=lambda kv: (-kv[1]["total"], kv[0]))
    ]
    return {
        "total_candidates": total,
        "with_1plus_pages": with_1,
        "with_2plus_pages": with_2,
        "https_count": https_n,
        "page_1plus_rate": _pct(with_1, total),
        "page_2plus_rate": _pct(with_2, total),
        "https_rate": _pct(https_n, total),
        "by_channel": by_channel,
    }


def _compute_triage_quality(conn, start_ts: str, end_ts: str) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT candidate_id, raw_text
           FROM prospect_evidence
           WHERE evidence_type='provider_triage'
             AND created_at >= ? AND created_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    cids = list({str(r["candidate_id"]) for r in rows})
    ch_map = _classify_channels_for_candidates(conn, cids)

    total = 0
    decisions: Counter[str] = Counter()
    low_conf = 0
    ch_tri: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        parsed = _safe_json(r["raw_text"], {})
        if not parsed:
            continue
        total += 1
        dec = str(parsed.get("decision") or "unknown").strip().lower()
        decisions[dec] += 1
        try:
            conf = float(parsed.get("confidence")) if parsed.get("confidence") is not None else None
        except (TypeError, ValueError):
            conf = None
        if conf is not None and conf < 0.75:
            low_conf += 1
        ch = ch_map.get(str(r["candidate_id"]), "other_discovery")
        ch_tri[ch]["total"] += 1
        ch_tri[ch][dec] += 1

    # Post-promotion false-positive / excluded check among promoted customers in window
    prom_rows = conn.execute(
        """SELECT id, excluded, stop_reason, exclude_reason
           FROM customers
           WHERE source_primary='Prospect Discovery'
             AND created_at >= ? AND created_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    prom_total = len(prom_rows)
    prom_excluded = sum(
        1 for r in prom_rows
        if int(r["excluded"] or 0) == 1 or bool(str(r["stop_reason"] or "").strip())
    )

    by_channel = [
        {
            "channel": ch,
            "label": PROMO_LEDGER.channel_label(ch),
            "total": int(ctr["total"]),
            "relevant_buyer": int(ctr["relevant_buyer"]),
            "uncertain": int(ctr["uncertain"]),
            "nonbuyer": int(ctr["nonbuyer"]),
            "relevant_rate": _pct(int(ctr["relevant_buyer"]), int(ctr["total"])),
            "uncertain_rate": _pct(int(ctr["uncertain"]), int(ctr["total"])),
            "nonbuyer_rate": _pct(int(ctr["nonbuyer"]), int(ctr["total"])),
        }
        for ch, ctr in sorted(ch_tri.items(), key=lambda kv: (-int(kv[1]["total"]), kv[0]))
    ]
    return {
        "total_triaged": total,
        "relevant_buyer": int(decisions["relevant_buyer"]),
        "uncertain": int(decisions["uncertain"]),
        "nonbuyer": int(decisions["nonbuyer"]),
        "low_confidence_count": low_conf,
        "relevant_rate": _pct(int(decisions["relevant_buyer"]), total),
        "uncertain_rate": _pct(int(decisions["uncertain"]), total),
        "nonbuyer_rate": _pct(int(decisions["nonbuyer"]), total),
        "low_conf_rate": _pct(low_conf, total),
        "promoted_in_window": prom_total,
        "post_promotion_excluded": prom_excluded,
        "false_positive_rate": _pct(prom_excluded, prom_total),
        "by_channel": by_channel,
    }


def _compute_contact_and_procurement(conn, start_ts: str, end_ts: str) -> dict[str, Any]:
    # 1) Prospect-side accepted contacts created in window
    pc_rows = conn.execute(
        """SELECT role_type, is_gateway, name, email
           FROM prospect_contacts
           WHERE verification_status='accepted'
             AND created_at >= ? AND created_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    pc_total = len(pc_rows)
    pc_named_dm = 0
    pc_generic_gw = 0
    role_dist: Counter[str] = Counter()
    for r in pc_rows:
        role = str(r["role_type"] or "unknown").strip().lower()
        role_dist[role] += 1
        has_name = bool(str(r["name"] or "").strip()) and not _is_generic_email(r["email"])
        if role in _DECISION_MAKER_ROLES and (has_name or not int(r["is_gateway"] or 0)):
            pc_named_dm += 1
        elif int(r["is_gateway"] or 0) == 1 or _is_generic_email(r["email"]):
            pc_generic_gw += 1

    # 2) CRM-side procurement contact research in window
    pr_rows = conn.execute(
        """SELECT pr.customer_id, pr.status, pr.attempt_count, pr.findings_json,
                  pr.covered_sources_json, pr.last_error,
                  c.country, c.sources, c.source_ref
           FROM crm_procurement_research pr
           LEFT JOIN customers c ON c.id = pr.customer_id
           WHERE pr.updated_at >= ? AND pr.updated_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    pr_list = [dict(r) for r in pr_rows]
    ref_cids = [str(r["source_ref"]) for r in pr_list if r.get("source_ref")]
    ch_map = _classify_channels_for_candidates(conn, ref_cids)

    status_ctr: Counter[str] = Counter()
    att_done: list[int] = []
    att_no_buyer: list[int] = []
    by_country_raw: dict[str, Counter[str]] = defaultdict(Counter)
    by_channel_raw: dict[str, Counter[str]] = defaultdict(Counter)
    source_hits: Counter[str] = Counter()

    for r in pr_list:
        st = str(r.get("status") or "unknown").strip().lower()
        status_ctr[st] += 1
        att = int(r.get("attempt_count") or 0)
        if st == "done":
            att_done.append(att)
        elif st == "done_no_buyer":
            att_no_buyer.append(att)

        ctry = str(r.get("country") or "Unknown").strip() or "Unknown"
        by_country_raw[ctry]["total"] += 1
        by_country_raw[ctry][st] += 1

        ch = _customer_origin_channel(r, ch_map)
        by_channel_raw[ch]["total"] += 1
        by_channel_raw[ch][st] += 1

        if st == "done":
            cov = _safe_json(r.get("covered_sources_json"), [])
            if isinstance(cov, list):
                for s in cov:
                    tok = str(s or "").strip().lower()
                    if tok:
                        source_hits[tok] += 1
            elif isinstance(cov, dict):
                for k, v in cov.items():
                    if v:
                        source_hits[str(k).strip().lower()] += 1

    done_n = int(status_ctr["done"])
    no_buyer_n = int(status_ctr["done_no_buyer"])
    deferred_n = int(status_ctr["deferred"])
    pr_total = len(pr_list)
    decided_n = done_n + no_buyer_n

    by_country = [
        {
            "country": ctry,
            "total": int(ctr["total"]),
            "done": int(ctr["done"]),
            "done_no_buyer": int(ctr["done_no_buyer"]),
            "deferred": int(ctr["deferred"]),
            "hit_rate": _pct(int(ctr["done"]), int(ctr["done"]) + int(ctr["done_no_buyer"])),
        }
        for ctry, ctr in sorted(
            by_country_raw.items(),
            key=lambda kv: (-(int(kv[1]["done"]) + int(kv[1]["done_no_buyer"])), -int(kv[1]["total"]), kv[0]),
        )[:12]
    ]
    by_channel = [
        {
            "channel": ch,
            "label": PROMO_LEDGER.channel_label(ch),
            "total": int(ctr["total"]),
            "done": int(ctr["done"]),
            "done_no_buyer": int(ctr["done_no_buyer"]),
            "deferred": int(ctr["deferred"]),
            "hit_rate": _pct(int(ctr["done"]), int(ctr["done"]) + int(ctr["done_no_buyer"])),
        }
        for ch, ctr in sorted(by_channel_raw.items(), key=lambda kv: (-int(kv[1]["total"]), kv[0]))
    ]
    return {
        "prospect_accepted_total": pc_total,
        "prospect_named_dm_count": pc_named_dm,
        "prospect_named_dm_rate": _pct(pc_named_dm, pc_total),
        "prospect_generic_gateway_count": pc_generic_gw,
        "prospect_generic_gateway_rate": _pct(pc_generic_gw, pc_total),
        "prospect_role_distribution": dict(role_dist),
        "procurement_total": pr_total,
        "procurement_done": done_n,
        "procurement_done_no_buyer": no_buyer_n,
        "procurement_deferred": deferred_n,
        "procurement_retry": int(status_ctr["retry"]),
        "procurement_result_review": int(status_ctr["result_review"]),
        "procurement_hit_rate": _pct(done_n, decided_n),
        "procurement_deferred_rate": _pct(deferred_n, pr_total),
        "avg_attempts_done": round(sum(att_done) / len(att_done), 2) if att_done else None,
        "avg_attempts_no_buyer": round(sum(att_no_buyer) / len(att_no_buyer), 2) if att_no_buyer else None,
        "by_country": by_country,
        "by_channel": by_channel,
        "done_source_coverage": dict(source_hits.most_common(8)),
    }


def _compute_commercial_outcomes(conn, start_ts: str, end_ts: str) -> dict[str, Any]:
    """Lagging commercial truth for promoted customers created in [start_ts, end_ts)."""
    cust_rows = conn.execute(
        """SELECT id, country, sources, source_ref
           FROM customers
           WHERE source_primary='Prospect Discovery'
             AND created_at >= ? AND created_at < ?""",
        (start_ts, end_ts),
    ).fetchall()
    custs = [dict(r) for r in cust_rows]
    cids = [str(c["id"]) for c in custs]
    if not cids:
        return {
            "promoted_customers": 0,
            "sent_customers": 0,
            "bounced_customers": 0,
            "replied_customers": 0,
            "bounce_rate": None,
            "reply_rate": None,
            "invalid_contact_rate": None,
            "draft_review_held_rate": None,
            "contact_cohorts": [],
        }

    # Fetch contacts, outbox, and inbound reply events for these promoted customers
    contacts_by_cid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    outbox_by_cid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    replied_cids: set[str] = set()
    bounced_event_cids: set[str] = set()

    for idx in range(0, len(cids), 400):
        chunk = cids[idx : idx + 400]
        ph = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"""SELECT customer_id, name, role, role_class, email, email_type,
                       email_status, is_do_not_send, verify_result
                FROM contacts
                WHERE customer_id IN ({ph})""",
            tuple(chunk),
        ).fetchall():
            contacts_by_cid[str(r["customer_id"])].append(dict(r))

        for r in conn.execute(
            f"""SELECT customer_id, to_addr, status, review_held_at,
                       delivery_status, last_bounce_at
                FROM email_outbox
                WHERE customer_id IN ({ph})""",
            tuple(chunk),
        ).fetchall():
            outbox_by_cid[str(r["customer_id"])].append(dict(r))

        rep_ph = ",".join("?" for _ in _REAL_REPLY_EVENT_TYPES)
        for r in conn.execute(
            f"""SELECT DISTINCT customer_id, event_type
                FROM events
                WHERE customer_id IN ({ph}) AND direction='in'
                  AND (event_type IN ({rep_ph}) OR event_type='退信')""",
            tuple(chunk) + _REAL_REPLY_EVENT_TYPES,
        ).fetchall():
            if r["event_type"] == "退信":
                bounced_event_cids.add(str(r["customer_id"]))
            else:
                replied_cids.add(str(r["customer_id"]))

    sent_cids: set[str] = set()
    bounced_cids: set[str] = set()
    total_drafts = 0
    held_drafts = 0
    verified_contacts = 0
    invalid_contacts = 0

    cohort_stats: dict[str, dict[str, int]] = {
        "named_direct": {"sent": 0, "replied": 0, "bounced": 0},
        "gateway_with_named_person": {"sent": 0, "replied": 0, "bounced": 0},
        "generic_gateway_only": {"sent": 0, "replied": 0, "bounced": 0},
    }

    for cid in cids:
        cts = contacts_by_cid.get(cid) or []
        obs = outbox_by_cid.get(cid) or []
        for ct in cts:
            vr = str(ct.get("verify_result") or "").strip().lower()
            es = str(ct.get("email_status") or "").strip().lower()
            if vr or es:
                verified_contacts += 1
                if "invalid" in vr or es in {"invalid", "bounced"}:
                    invalid_contacts += 1

        has_sent = False
        has_bounce = cid in bounced_event_cids
        first_sent_to = ""
        for ob in obs:
            st = str(ob.get("status") or "").lower()
            if st in {"awaiting_approval", "approved", "scheduled", "sending", "sent", "failed"}:
                total_drafts += 1
                if ob.get("review_held_at"):
                    held_drafts += 1
            if st == "sent":
                has_sent = True
                if not first_sent_to:
                    first_sent_to = str(ob.get("to_addr") or "").strip().lower()
            if ob.get("last_bounce_at") or str(ob.get("delivery_status") or "").lower() == "bounced":
                has_bounce = True

        if has_sent:
            sent_cids.add(cid)
            if has_bounce:
                bounced_cids.add(cid)
            # Determine contact cohort for this sent customer
            has_named_person = any(
                bool(str(ct.get("name") or "").strip())
                and str(ct.get("name") or "").strip().lower() not in {"info", "sales", "contact", "team", "admin", "purchasing"}
                for ct in cts
            )
            if first_sent_to and not _is_generic_email(first_sent_to):
                cohort = "named_direct"
            elif has_named_person:
                cohort = "gateway_with_named_person"
            else:
                cohort = "generic_gateway_only"
            cohort_stats[cohort]["sent"] += 1
            if cid in replied_cids:
                cohort_stats[cohort]["replied"] += 1
            if has_bounce:
                cohort_stats[cohort]["bounced"] += 1

    cohort_labels = {
        "named_direct": "实名直联邮箱",
        "gateway_with_named_person": "公邮 + 确切决策人姓名",
        "generic_gateway_only": "纯公邮通用转介",
    }
    cohorts_out = [
        {
            "cohort": k,
            "label": cohort_labels[k],
            "sent": v["sent"],
            "replied": v["replied"],
            "bounced": v["bounced"],
            "reply_rate": _pct(v["replied"], v["sent"]),
            "bounce_rate": _pct(v["bounced"], v["sent"]),
        }
        for k, v in cohort_stats.items()
    ]
    return {
        "promoted_customers": len(cids),
        "sent_customers": len(sent_cids),
        "bounced_customers": len(bounced_cids),
        "replied_customers": len(replied_cids & sent_cids),
        "bounce_rate": _pct(len(bounced_cids), len(sent_cids)),
        "reply_rate": _pct(len(replied_cids & sent_cids), len(sent_cids)),
        "invalid_contact_rate": _pct(invalid_contacts, verified_contacts),
        "draft_review_held_rate": _pct(held_drafts, total_drafts),
        "contact_cohorts": cohorts_out,
    }


def _evaluate_alerts_and_actions(
    website: dict[str, Any],
    triage: dict[str, Any],
    contact_proc: dict[str, Any],
    outcomes: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    alerts: list[dict[str, Any]] = []

    def _add(code: str, severity: str, metric: str, value: float | None, threshold: float, action_target: str, action_hint: str):
        alerts.append({
            "code": code,
            "severity": severity,
            "metric": metric,
            "value": value,
            "threshold": threshold,
            "action_target": action_target,
            "action_hint": action_hint,
        })

    wp1 = website.get("page_1plus_rate")
    if wp1 is not None and int(website.get("total_candidates") or 0) >= 5:
        th = THRESHOLDS["website_page_1plus_rate"]
        if wp1 < th["red_below"]:
            _add("website_page_coverage_low", "red", "page_1plus_rate", wp1, th["red_below"], "website_fetcher", "核查采集通道 website_page 落库与 HTTPS 跳转，优先对失败渠道补抓子页")
        elif wp1 < th["yellow_below"]:
            _add("website_page_coverage_low", "yellow", "page_1plus_rate", wp1, th["yellow_below"], "website_fetcher", "检查抓页超时/防爬域名分布，优化首页与 /products /contact 探测策略")

    unc = triage.get("uncertain_rate")
    if unc is not None and int(triage.get("total_triaged") or 0) >= 10:
        th = THRESHOLDS["triage_uncertain_rate"]
        if unc > th["red_above"]:
            _add("triage_uncertain_high", "red", "uncertain_rate", unc, th["red_above"], "triage_prompt_and_pages", "抓页文本不足或非英语站点未识别，检查深页抓取比例与 AI 初筛上下文")
        elif unc > th["yellow_above"]:
            _add("triage_uncertain_high", "yellow", "uncertain_rate", unc, th["yellow_above"], "triage_prompt_and_pages", "抽检 uncertain 样本，补齐 /about /products 子页覆盖以减少证据不足")

    lcf = triage.get("low_conf_rate")
    if lcf is not None and int(triage.get("total_triaged") or 0) >= 10:
        th = THRESHOLDS["triage_low_conf_rate"]
        if lcf > th["red_above"]:
            _add("triage_low_conf_high", "red", "low_conf_rate", lcf, th["red_above"], "triage_evidence_quality", "低置信度初筛偏高，核查官网抓取正文是否被导航栏/Cookie 弹窗占满")
        elif lcf > th["yellow_above"]:
            _add("triage_low_conf_high", "yellow", "low_conf_rate", lcf, th["yellow_above"], "triage_evidence_quality", "抽检 conf<0.75 样本，精简官网导航噪音提升正文信噪比")

    phr = contact_proc.get("procurement_hit_rate")
    pr_decided = int(contact_proc.get("procurement_done") or 0) + int(contact_proc.get("procurement_done_no_buyer") or 0)
    if phr is not None and pr_decided >= 10:
        th = THRESHOLDS["procurement_hit_rate"]
        if phr < th["red_below"]:
            _add("procurement_hit_rate_low", "red", "procurement_hit_rate", phr, th["red_below"], "procurement_search_queries", "采购背调命中率过低，按低命中市场定向优化多语种团队页路径与搜索词")
        elif phr < th["yellow_below"]:
            _add("procurement_hit_rate_low", "yellow", "procurement_hit_rate", phr, th["yellow_below"], "procurement_search_queries", "抽检 done_no_buyer 样本定位漏挖原因（官网团队页未抓 / 本地语种岗位词缺失）")

    pdef = contact_proc.get("procurement_deferred_rate")
    if pdef is not None and int(contact_proc.get("procurement_total") or 0) >= 10:
        th = THRESHOLDS["procurement_deferred_rate"]
        if pdef > th["red_above"]:
            _add("procurement_deferred_high", "red", "procurement_deferred_rate", pdef, th["red_above"], "post_promotion_handoff", "大量客户因缺官网资料被 deferred，检查晋升交接与业务背调衔接")
        elif pdef > th["yellow_above"]:
            _add("procurement_deferred_high", "yellow", "procurement_deferred_rate", pdef, th["yellow_above"], "post_promotion_handoff", "关注 deferred 客户归因，避免无官网/未建档客户长期停滞")

    br = outcomes.get("bounce_rate")
    if br is not None and int(outcomes.get("sent_customers") or 0) >= 10:
        th = THRESHOLDS["promoted_bounce_rate"]
        if br > th["red_above"]:
            _add("promoted_bounce_rate_high", "red", "bounce_rate", br, th["red_above"], "contact_verification", "新晋升客户实发退信率偏高，立即核查邮箱提取来源与 QEV 校验门禁")
        elif br > th["yellow_above"]:
            _add("promoted_bounce_rate_high", "yellow", "bounce_rate", br, th["yellow_above"], "contact_verification", "复核近期退信邮箱来源（官网旧页 vs 第三方线索），收紧高退信来源置信度")

    nb_th = THRESHOLDS["channel_nonbuyer_rate"]
    for row in triage.get("by_channel") or []:
        if int(row.get("total") or 0) >= nb_th["min_sample"] and (row.get("nonbuyer_rate") or 0) > nb_th["yellow_above"]:
            _add(
                f"channel_nonbuyer_noisy:{row['channel']}",
                "yellow",
                f"nonbuyer_rate({row['channel']})",
                row["nonbuyer_rate"],
                nb_th["yellow_above"],
                "channel_prefilter",
                f"渠道「{row['label']}」非买家占比偏高，建议在前置采集词表补充非买家排除词或下调权重",
            )

    severities = {a["severity"] for a in alerts}
    overall = "red" if "red" in severities else ("yellow" if "yellow" in severities else "green")
    return overall, alerts


def compute_scorecard(conn, *, days: int = 7, as_of: str | None = None) -> dict[str, Any]:
    """Compute full 4-layer research quality scorecard with previous-window comparison."""
    win_days = max(1, min(int(days or 7), 90))
    now_dt = _parse_as_of(as_of)
    cur_start = _fmt_ts(now_dt - dt.timedelta(days=win_days))
    cur_end = _fmt_ts(now_dt + dt.timedelta(seconds=1))
    prev_start = _fmt_ts(now_dt - dt.timedelta(days=win_days * 2))
    prev_end = cur_start

    # Commercial outcomes need at least 30 days for meaningful send/reply sample size
    outcome_days = max(win_days, 30)
    out_start = _fmt_ts(now_dt - dt.timedelta(days=outcome_days))

    cur_web = _compute_website_coverage(conn, cur_start, cur_end)
    prev_web = _compute_website_coverage(conn, prev_start, prev_end)

    cur_tri = _compute_triage_quality(conn, cur_start, cur_end)
    prev_tri = _compute_triage_quality(conn, prev_start, prev_end)

    cur_cp = _compute_contact_and_procurement(conn, cur_start, cur_end)
    prev_cp = _compute_contact_and_procurement(conn, prev_start, prev_end)

    outcomes = _compute_commercial_outcomes(conn, out_start, cur_end)
    overall_health, alerts = _evaluate_alerts_and_actions(cur_web, cur_tri, cur_cp, outcomes)

    return {
        "ok": True,
        "version": VERSION,
        "generated_at": _fmt_ts(now_dt),
        "window_days": win_days,
        "outcome_window_days": outcome_days,
        "period": {"start": cur_start, "end": _fmt_ts(now_dt)},
        "previous_period": {"start": prev_start, "end": prev_end},
        "overall_health": overall_health,
        "kpis": {
            "website_page_1plus_rate": {
                "value": cur_web["page_1plus_rate"],
                "previous": prev_web["page_1plus_rate"],
                "delta_pp": _delta_pp(cur_web["page_1plus_rate"], prev_web["page_1plus_rate"]),
                "sample": cur_web["total_candidates"],
            },
            "triage_low_conf_rate": {
                "value": cur_tri["low_conf_rate"],
                "previous": prev_tri["low_conf_rate"],
                "delta_pp": _delta_pp(cur_tri["low_conf_rate"], prev_tri["low_conf_rate"]),
                "sample": cur_tri["total_triaged"],
            },
            "procurement_hit_rate": {
                "value": cur_cp["procurement_hit_rate"],
                "previous": prev_cp["procurement_hit_rate"],
                "delta_pp": _delta_pp(cur_cp["procurement_hit_rate"], prev_cp["procurement_hit_rate"]),
                "sample": cur_cp["procurement_done"] + cur_cp["procurement_done_no_buyer"],
            },
            "promoted_bounce_rate": {
                "value": outcomes["bounce_rate"],
                "sample": outcomes["sent_customers"],
                "reply_rate": outcomes["reply_rate"],
            },
        },
        "website_coverage": cur_web,
        "triage_quality": cur_tri,
        "contact_and_procurement": cur_cp,
        "commercial_outcomes": outcomes,
        "alerts": alerts,
        "thresholds": THRESHOLDS,
    }


def build_weekly_audit_sample(
    conn,
    *,
    days: int = 7,
    per_bucket: int = 5,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Build a stratified 4x5 (default 20-company) golden review sample to drive weekly quality iteration."""
    win_days = max(1, min(int(days or 7), 90))
    n = max(1, min(int(per_bucket or 5), 15))
    now_dt = _parse_as_of(as_of)
    start_ts = _fmt_ts(now_dt - dt.timedelta(days=win_days))

    # Bucket 1: Procurement research DONE (verify true buyer / correct person / no hallucination)
    b_done = [
        dict(r)
        for r in conn.execute(
            """SELECT pr.customer_id, c.name, c.country, c.domain, c.source_ref, c.sources,
                      pr.status, pr.attempt_count, pr.findings_json, pr.updated_at
               FROM crm_procurement_research pr
               JOIN customers c ON c.id = pr.customer_id
               WHERE pr.status='done' AND pr.updated_at >= ?
               ORDER BY pr.updated_at DESC LIMIT ?""",
            (start_ts, n),
        ).fetchall()
    ]

    # Bucket 2: Procurement research DONE_NO_BUYER (audit false-negative / missed decision makers)
    b_no_buyer = [
        dict(r)
        for r in conn.execute(
            """SELECT pr.customer_id, c.name, c.country, c.domain, c.source_ref, c.sources,
                      pr.status, pr.attempt_count, pr.last_error, pr.updated_at
               FROM crm_procurement_research pr
               JOIN customers c ON c.id = pr.customer_id
               WHERE pr.status='done_no_buyer' AND pr.updated_at >= ?
               ORDER BY pr.updated_at DESC LIMIT ?""",
            (start_ts, n),
        ).fetchall()
    ]

    # Bucket 3: Newly promoted relevant buyers (audit false-positive nonbuyers slipping into CRM)
    b_promoted = [
        dict(r)
        for r in conn.execute(
            """SELECT c.id AS customer_id, c.name, c.country, c.domain, c.source_ref, c.sources,
                      c.status, c.created_at AS updated_at
               FROM customers c
               WHERE c.source_primary='Prospect Discovery' AND c.created_at >= ?
               ORDER BY c.created_at DESC LIMIT ?""",
            (start_ts, n),
        ).fetchall()
    ]

    # Bucket 4: Prospect triage uncertain / nonbuyer (audit over-rejection or missing pages)
    b_triage_edge = [
        dict(r)
        for r in conn.execute(
            """SELECT pc.id AS candidate_id, pc.company_name AS name, pc.country, pc.domain,
                      pc.discovery_status, pe.raw_text, pe.created_at AS updated_at
               FROM prospect_evidence pe
               JOIN prospect_candidates pc ON pc.id = pe.candidate_id
               WHERE pe.evidence_type='provider_triage' AND pe.created_at >= ?
                 AND (pe.raw_text LIKE '%"uncertain"%' OR pe.raw_text LIKE '%"nonbuyer"%')
               ORDER BY pe.created_at DESC LIMIT ?""",
            (start_ts, n),
        ).fetchall()
    ]

    ref_ids = [
        str(r.get("source_ref") or r.get("candidate_id") or "")
        for r in (b_done + b_no_buyer + b_promoted + b_triage_edge)
        if r.get("source_ref") or r.get("candidate_id")
    ]
    ch_map = _classify_channels_for_candidates(conn, list(set(ref_ids)))

    def _fmt_cust_item(r: dict[str, Any], bucket: str, check_prompt: str, summary: str) -> dict[str, Any]:
        ch = _customer_origin_channel(r, ch_map)
        return {
            "bucket": bucket,
            "entity_type": "customer",
            "entity_id": str(r.get("customer_id") or ""),
            "candidate_id": str(r.get("source_ref") or ""),
            "name": str(r.get("name") or ""),
            "country": str(r.get("country") or ""),
            "domain": str(r.get("domain") or ""),
            "channel": ch,
            "channel_label": PROMO_LEDGER.channel_label(ch),
            "updated_at": str(r.get("updated_at") or "")[:19],
            "summary": summary[:180],
            "audit_question": check_prompt,
        }

    items: list[dict[str, Any]] = []
    for r in b_done:
        f = _safe_json(r.get("findings_json"), {})
        role_hint = str((f.get("best_contact") or {}).get("role") or (f.get("best_contact") or {}).get("name") or "已命中决策人") if isinstance(f, dict) else "已命中决策人"
        items.append(_fmt_cust_item(r, "procurement_done", "核对：挖出的联系人是否确为该公司采购/决策人且来源真实？", f"done (att={r.get('attempt_count')}) · {role_hint}"))
    for r in b_no_buyer:
        items.append(_fmt_cust_item(r, "procurement_no_buyer", "核对：官网团队页或公开搜索是否存在漏挖的采购/管理联系人？", f"done_no_buyer (att={r.get('attempt_count')})"))
    for r in b_promoted:
        items.append(_fmt_cust_item(r, "newly_promoted", "核对：主体业务是否真实匹配我方产品，有无设备商/贸易同行误晋升？", f"CRM状态={r.get('status')}"))
    for r in b_triage_edge:
        cid = str(r.get("candidate_id") or "")
        ch = ch_map.get(cid, "other_discovery")
        parsed = _safe_json(r.get("raw_text"), {})
        dec = str(parsed.get("decision") or "edge")
        conf = parsed.get("confidence")
        role_txt = str(parsed.get("business_role") or "")[:60]
        items.append({
            "bucket": "triage_edge",
            "entity_type": "prospect",
            "entity_id": cid,
            "candidate_id": cid,
            "name": str(r.get("name") or ""),
            "country": str(r.get("country") or ""),
            "domain": str(r.get("domain") or ""),
            "channel": ch,
            "channel_label": PROMO_LEDGER.channel_label(ch),
            "updated_at": str(r.get("updated_at") or "")[:19],
            "summary": f"{dec} (conf={conf}) · {role_txt}",
            "audit_question": "核对：是否存在真实目标买家被误判为 nonbuyer，或因缺官网页陷入 uncertain？",
        })

    return {
        "ok": True,
        "version": VERSION,
        "generated_at": _fmt_ts(now_dt),
        "window_days": win_days,
        "per_bucket": n,
        "total_sampled": len(items),
        "bucket_counts": dict(Counter(x["bucket"] for x in items)),
        "items": items,
    }
