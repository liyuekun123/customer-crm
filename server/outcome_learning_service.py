"""P2-01 read-only Outcome Fact v1.

This layer unifies Prospect source attribution with downstream CRM/V3 facts. It is
strictly observational: no discovery setting, quota, cadence, approval or outbound
policy is changed here.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

import prospect_source_roi as PSR

VERSION = "outcome-fact-v1"
_OUT_EVENT_EXCLUDED = {"准备", "状态变更", "退信", "自动回复"}
_REPLY_EXCLUDED_INTENTS = {"自动回复", "休假中", "无关推销"}


def _loads(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw:
        return []
    try:
        value = json.loads(str(raw))
    except Exception:
        return []
    return [str(x).strip() for x in value if str(x).strip()] if isinstance(value, list) else []


def _uniq(values) -> list[str]:
    seen = set()
    out = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _contact_role_type(role_class: Any, role: Any) -> str:
    """Normalize CRM contact labels to the role vocabulary used by Agent ranking."""
    rc = str(role_class or "").strip()
    text = str(role or "").strip().lower()
    if rc == "采购" or any(x in text for x in ("procurement", "purchasing", "sourcing", "buyer")):
        return "procurement"
    if "supply chain" in text:
        return "supply_chain"
    if rc == "R&D" or any(x in text for x in ("r&d", "research")):
        return "rd"
    if any(x in text for x in ("technical", "technology")):
        return "technical"
    if any(x in text for x in ("product manager", "product director")):
        return "product"
    if rc == "老板" or any(x in text for x in ("director", "manager", "owner", "ceo", "chief executive")):
        return "management"
    if any(x in text for x in ("sales", "commercial", "export")):
        return "sales_referral"
    return "general"


def _strict_opportunities(conn, candidate_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM sales_opportunities WHERE source_candidate_id=?
           ORDER BY created_at,id""",
        (candidate_id,),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["product_codes"] = _loads(item.get("product_codes_json"))
        out.append(item)
    return out


def _stage_seen(conn, opp_id: str, stage: str, current_stage: str) -> bool:
    if current_stage == stage:
        return True
    return bool(conn.execute(
        """SELECT 1 FROM change_log
           WHERE entity='sales_opportunities' AND entity_id=? AND field='stage'
             AND (new_value=? OR old_value=?) LIMIT 1""",
        (opp_id, stage, stage),
    ).fetchone())


def _sent_rows(conn, customer_id: str) -> tuple[list[dict], list[dict], list[dict]]:
    email = [dict(r) for r in conn.execute(
        """SELECT e.id,e.contact_id,e.task_id,t.task_type,t.inferred_task_type
           FROM email_outbox e LEFT JOIN tasks t ON t.id=e.task_id
           WHERE e.customer_id=? AND e.status IN ('sent','sent_archive_failed')""",
        (customer_id,),
    ).fetchall()]
    wa = [dict(r) for r in conn.execute(
        """SELECT w.id,w.contact_id,w.task_id,t.task_type,t.inferred_task_type
           FROM whatsapp_outbox w LEFT JOIN tasks t ON t.id=w.task_id
           WHERE w.customer_id=? AND w.status='sent'""",
        (customer_id,),
    ).fetchall()]
    events = [dict(r) for r in conn.execute(
        """SELECT id,contact_id,channel,event_type,intent,source FROM events
           WHERE customer_id=? AND direction='out'
             AND COALESCE(event_type,'') NOT IN ('准备','状态变更','退信','自动回复')""",
        (customer_id,),
    ).fetchall()]
    return email, wa, events


def candidate_fact(conn, candidate_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise ValueError(f"candidate {candidate_id} not found")
    c = dict(row)
    attrs = PSR.candidate_sources(conn, candidate_id)
    customer_id = str(c.get("crm_customer_id") or "").strip() or None
    opps = _strict_opportunities(conn, candidate_id)
    opp_ids = [x["id"] for x in opps]

    matched_products = [r["product_code"] for r in conn.execute(
        """SELECT product_code FROM prospect_product_matches
           WHERE candidate_id=? ORDER BY match_score DESC,product_code""",
        (candidate_id,),
    ).fetchall()]
    products = _uniq(matched_products + [p for o in opps for p in o.get("product_codes") or []])
    applications = _uniq(o.get("application") for o in opps if o.get("application"))

    email_sent: list[dict] = []
    wa_sent: list[dict] = []
    out_events: list[dict] = []
    inbound_rows: list[dict] = []
    if customer_id:
        email_sent, wa_sent, out_events = _sent_rows(conn, customer_id)
        inbound_rows = [dict(r) for r in conn.execute(
            """SELECT id,contact_id,channel,event_type,intent FROM events
               WHERE customer_id=? AND direction='in'
                 AND event_type IN ('客户回复','询价')""",
            (customer_id,),
        ).fetchall()]

    contacted = bool(email_sent or wa_sent or out_events)
    email_reply = bool(customer_id and conn.execute(
        """SELECT 1 FROM email_inbound
           WHERE customer_id=? AND kind='reply' AND match_status='applied' LIMIT 1""",
        (customer_id,),
    ).fetchone())
    replied = email_reply or any(
        str(r.get("intent") or "") not in _REPLY_EXCLUDED_INTENTS for r in inbound_rows
    )

    quoted = False
    sampled = False
    trial = False
    won = False
    lost = False
    if opp_ids:
        marks = ",".join("?" for _ in opp_ids)
        quoted = bool(conn.execute(
            f"SELECT 1 FROM quotes WHERE opportunity_id IN ({marks}) LIMIT 1", opp_ids
        ).fetchone())
        sampled = bool(conn.execute(
            f"SELECT 1 FROM opportunity_samples WHERE opportunity_id IN ({marks}) LIMIT 1", opp_ids
        ).fetchone())
        for opp in opps:
            stage = str(opp.get("stage") or "")
            trial = trial or _stage_seen(conn, opp["id"], "trial", stage)
            won = won or stage == "won"
            lost = lost or stage == "lost"

    contact_ids = _uniq(
        [x.get("contact_id") for x in email_sent]
        + [x.get("contact_id") for x in wa_sent]
        + [x.get("contact_id") for x in out_events]
    )
    contact_roles = []
    if contact_ids:
        marks = ",".join("?" for _ in contact_ids)
        for r in conn.execute(
            f"SELECT role_class,role FROM contacts WHERE id IN ({marks})", contact_ids
        ).fetchall():
            contact_roles.append(_contact_role_type(r["role_class"], r["role"]))
    contact_roles = _uniq(contact_roles)

    channels = _uniq(
        (["email"] if email_sent else [])
        + (["whatsapp"] if wa_sent else [])
        + [str(x.get("channel") or "").lower() for x in out_events]
    )
    message_intents = _uniq(
        [x.get("task_type") or x.get("inferred_task_type") for x in email_sent + wa_sent]
        + [x.get("event_type") or x.get("source") for x in out_events]
    )
    inbound_intents = _uniq(x.get("intent") or x.get("event_type") for x in inbound_rows)

    milestones = {
        "discovered": True,
        "qualified": bool(PSR._is_qualified_candidate(conn, c)),
        "promoted": bool(customer_id or c.get("discovery_status") == "promoted_to_crm"),
        "contacted": contacted,
        "replied": replied,
        "quoted": quoted,
        "sampled": sampled,
        "trial": trial,
        "won": won,
        "lost": lost,
    }
    order = ["won", "trial", "sampled", "quoted", "replied", "contacted", "promoted", "qualified", "discovered"]
    highest = next((x for x in order if milestones[x]), "discovered")

    customer_level = {"quoted_any": False, "won_legacy": False}
    if customer_id:
        customer_level["quoted_any"] = bool(conn.execute(
            "SELECT 1 FROM quotes WHERE customer_id=? LIMIT 1", (customer_id,)
        ).fetchone())
        cust = conn.execute("SELECT status FROM customers WHERE id=?", (customer_id,)).fetchone()
        customer_level["won_legacy"] = bool(
            cust and str(cust["status"] or "").strip().lower() in PSR.WON_STATUSES
        )

    return {
        "version": VERSION,
        "candidate_id": candidate_id,
        "customer_id": customer_id,
        "company_name": c.get("company_name"),
        "country": c.get("country") or c.get("target_country"),
        "company_type": c.get("company_type"),
        "buyer_fit": c.get("buyer_fit"),
        "source_primary": attrs["primary"],
        "source_assisted": attrs["assisted"],
        "products": products,
        "applications": applications,
        "channels": channels,
        "contact_roles": contact_roles,
        "message_intents": message_intents,
        "inbound_intents": inbound_intents,
        "strict_opportunity_ids": opp_ids,
        "opportunity_stages": _uniq(x.get("stage") for x in opps),
        "milestones": milestones,
        "highest_positive_milestone": highest,
        "customer_level_fallback": customer_level,
        "attribution_policy": "strict V3 opportunity outcomes require sales_opportunities.source_candidate_id; customer-level fallback is reported separately and never silently credited",
        "read_only": True,
        "strategy_mutation_allowed": False,
    }


def _blank(value: str) -> dict[str, Any]:
    return {
        "value": value,
        "prospects": 0,
        "qualified": 0,
        "promoted": 0,
        "contacted": 0,
        "replied": 0,
        "quoted": 0,
        "sampled": 0,
        "trial": 0,
        "won": 0,
        "lost": 0,
    }


def _add(row: dict[str, Any], fact: dict[str, Any]) -> None:
    row["prospects"] += 1
    m = fact["milestones"]
    for key in ("qualified", "promoted", "contacted", "replied", "quoted", "sampled", "trial", "won", "lost"):
        row[key] += int(bool(m.get(key)))


def _finish(row: dict[str, Any]) -> dict[str, Any]:
    def rate(n, d):
        return round(n / d, 4) if d else None
    row["rates"] = {
        "qualification_rate": rate(row["qualified"], row["prospects"]),
        "promotion_rate": rate(row["promoted"], row["prospects"]),
        "contact_rate": rate(row["contacted"], row["promoted"]),
        "reply_rate": rate(row["replied"], row["contacted"]),
        "quote_rate": rate(row["quoted"], row["contacted"]),
        "sample_rate": rate(row["sampled"], row["contacted"]),
        "trial_rate": rate(row["trial"], max(row["quoted"], row["sampled"])),
        "win_rate": rate(row["won"], max(row["quoted"], row["sampled"], row["trial"])),
    }
    return row


def snapshot(
    conn, *, country: str = "", product_code: str = "", date_from: str = "", date_to: str = "", limit: int = 1000,
) -> dict[str, Any]:
    where = ["1=1"]
    args: list[Any] = []
    if country:
        where.append("(country=? OR target_country=?)")
        args.extend([country, country])
    if date_from:
        where.append("COALESCE(created_at,'')>=?")
        args.append(date_from)
    if date_to:
        where.append("COALESCE(created_at,'')<=?")
        args.append(date_to + " 23:59:59" if len(date_to) == 10 else date_to)
    rows = conn.execute(
        "SELECT id FROM prospect_candidates WHERE " + " AND ".join(where) + " ORDER BY created_at,id LIMIT ?",
        args + [max(1, min(int(limit or 1000), 5000))],
    ).fetchall()
    facts = [candidate_fact(conn, r["id"]) for r in rows]
    if product_code:
        facts = [f for f in facts if product_code in f["products"]]

    dimensions: dict[str, dict[str, dict[str, Any]]] = {
        key: defaultdict(dict) for key in (
            "source", "country", "product", "application", "company_type",
            "outreach_channel", "contact_role", "message_intent",
        )
    }

    def add_dim(name: str, values: list[str], fact: dict[str, Any]):
        vals = _uniq(values) or ["(unknown)"]
        bucket = dimensions[name]
        for value in vals:
            if value not in bucket or not bucket[value]:
                bucket[value] = _blank(value)
            _add(bucket[value], fact)

    total = _blank("all")
    for fact in facts:
        _add(total, fact)
        add_dim("source", [fact["source_primary"]["source_key"]], fact)
        add_dim("country", [fact.get("country") or "(unknown)"], fact)
        add_dim("product", fact.get("products") or [], fact)
        add_dim("application", fact.get("applications") or [], fact)
        add_dim("company_type", [fact.get("company_type") or "(unknown)"], fact)
        add_dim("outreach_channel", fact.get("channels") or [], fact)
        add_dim("contact_role", fact.get("contact_roles") or [], fact)
        add_dim("message_intent", fact.get("message_intents") or [], fact)

    rendered = {}
    for name, bucket in dimensions.items():
        rendered[name] = sorted(
            (_finish(dict(row)) for row in bucket.values()),
            key=lambda x: (-x["prospects"], x["value"]),
        )
    return {
        "version": VERSION,
        "filters": {
            "country": country or None,
            "product_code": product_code or None,
            "date_from": date_from or None,
            "date_to": date_to or None,
        },
        "totals": _finish(total),
        "dimensions": rendered,
        "facts": facts,
        "fact_count": len(facts),
        "read_only": True,
        "strategy_mutation_allowed": False,
        "notes": [
            "Source/country/company_type are single-valued candidate dimensions; product/application/channel/contact_role/message_intent can be multi-valued.",
            "Won/lost and trial are credited only through V3 opportunities explicitly linked by source_candidate_id.",
            "Customer-level quote/won fallback is exposed inside each fact but is not silently credited to strict V3 outcome milestones.",
        ],
    }
