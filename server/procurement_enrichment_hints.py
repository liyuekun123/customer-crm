"""Shared grounded-hint extraction, enrichment audit ledger, and verified contact promotion.

Bridges AI procurement research (including unopened/login-walled LinkedIn or 403
citations and official Impressum executive listings) with:
- Hunter.io / Apollo.io B2B Email Finder (`procurement_b2b_email_finder_service.py`)
- Controlled Pattern + QEV Live Verification (`procurement_email_pattern_qev_service.py`)
- V3 Pre-Write Exhaustion Gate (`prospect_procurement_first_v3.py`)

Safety & Compliance Invariants:
- NEVER scrapes or bypasses LinkedIn login/anti-bot walls.
- Unverified AI hints are NEVER inserted into `contacts` or used for outreach directly.
- A grounded hint is materialized into `contacts` ONLY AFTER independent live QEV
  verification confirms `verdict='valid'`, `accept_all=0`, `disposable=0`, and
  `safe_to_send=1` on the target customer's corporate domain.
- Audit records are compact and structured (codes, IDs, counts) with zero verbose prose.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from db import IdGen, now_str

logger = logging.getLogger(__name__)

VERSION = "procurement-enrichment-hints-v2"
MAX_HINTS_PER_CUSTOMER = 4
MAX_FALLBACK_GATE_TARGETS = 2
MAX_DECISION_CALLS_PER_CUSTOMER = 6

_DECISION_STATS = {
    "hint_screen_calls": 0,
    "hint_rescued_multilingual": 0,
    "hint_rejected_noise": 0,
    "hint_rank_scored": 0,
    "hint_decision_errors": 0,
}

_DECISION_BUCKET_TO_RANK = {
    "procurement_buyer": 0,
    "rd_technical_formulation": 2,
    "owner_ceo_md": 3,
}


def decision_hint_stats() -> dict[str, int]:
    """Return structured counters for Google Decision hint screening & ranking."""
    return dict(_DECISION_STATS)

_DPO_OR_PRIVACY_RE = re.compile(
    r"(?:data\s*protection|datenschutz|privacy\s*officer|\bdpo\b|gdpr|"
    r"compliance\s*officer|legal\s*counsel|webmaster|press|media\s*relations|"
    r"human\s*resources|\bhr\b|recruit|talent|marketing\s*manager|"
    r"account\s*executive|sales\s*rep|business\s*development)",
    re.I,
)

_LINKEDIN_IN_RE = re.compile(
    r"https?://(?:[A-Za-z0-9-]+\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+/?",
    re.I,
)

_HUNTER_PATTERN_MAP = {
    "{first}.{last}": "first.last",
    "{f}.{last}": "f.last",
    "{first}_{last}": "first_last",
    "{first}-{last}": "first-last",
    "{first}{last}": "firstlast",
    "{f}{last}": "flast",
    "{first}.{l}": "first.l",
    "{f}_{last}": "f_last",
    "{first}{l}": "firstl",
    "{last}.{first}": "last.first",
    "{last}.{f}": "last.f",
    "{last}{f}": "lastf",
    "{first}": "first",
}


def ensure_schema(conn) -> None:
    """Create compact enrichment audit table (SQLite runtime; PG17 managed via migrator)."""
    import database_access as DB_ACCESS

    if DB_ACCESS.db_dialect(conn) == "postgresql":
        return
    conn.execute(
        """CREATE TABLE IF NOT EXISTS crm_procurement_enrichment_audit (
               customer_id TEXT NOT NULL,
               domain TEXT NOT NULL,
               stage TEXT NOT NULL,
               candidate_key TEXT NOT NULL,
               status TEXT NOT NULL,
               email_found TEXT NOT NULL DEFAULT '',
               provider TEXT NOT NULL DEFAULT '',
               attempted_at TEXT NOT NULL,
               meta_json TEXT NOT NULL DEFAULT '{}',
               PRIMARY KEY (customer_id, domain, stage, candidate_key)
           )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_crm_proc_enrich_cust_dom
               ON crm_procurement_enrichment_audit (customer_id, domain, stage)"""
    )


def _table_exists(conn, table_name: str) -> bool:
    try:
        if getattr(conn, "_is_pg_compat", False):
            row = conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = ? LIMIT 1",
                (table_name,),
            ).fetchone()
            return bool(row)
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        return bool(row)
    except Exception as exc:
        logger.warning("procurement_enrichment_hints._table_exists(%s) failed: %s", table_name, exc)
        return False


def normalize_candidate_key(name: str | None) -> str:
    """Deterministic ASCII key for deduplicating a person across contacts and hints."""
    import procurement_email_pattern_qev_service as PQ

    parsed = PQ.parse_person_name(name)
    if not parsed:
        return ""
    return f"{parsed[0]}:{parsed[1]}"


def hunter_pattern_to_template(pattern: str | None) -> str | None:
    """Map Hunter.io domain-search pattern string (e.g. '{f}.{last}') to EMAIL_TEMPLATES key."""
    raw = str(pattern or "").strip().lower()
    return _HUNTER_PATTERN_MAP.get(raw)


def record_attempt(
    conn,
    customer_id: str,
    domain: str,
    stage: str,
    candidate_key: str,
    status: str,
    *,
    email_found: str = "",
    provider: str = "",
    meta: dict[str, Any] | None = None,
    stamp: str | None = None,
) -> None:
    """Upsert a compact structured enrichment audit entry."""
    ensure_schema(conn)
    ts = stamp or now_str()
    clean_dom = str(domain or "").strip().lower()
    clean_key = str(candidate_key or "*").strip().lower() or "*"
    compact_meta = json.dumps(meta or {}, ensure_ascii=False, separators=(",", ":"))[:1200]
    conn.execute(
        """INSERT INTO crm_procurement_enrichment_audit (
               customer_id, domain, stage, candidate_key, status,
               email_found, provider, attempted_at, meta_json
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (customer_id, domain, stage, candidate_key)
           DO UPDATE SET
               status = excluded.status,
               email_found = CASE WHEN excluded.email_found <> '' THEN excluded.email_found
                                  ELSE crm_procurement_enrichment_audit.email_found END,
               provider = CASE WHEN excluded.provider <> '' THEN excluded.provider
                               ELSE crm_procurement_enrichment_audit.provider END,
               attempted_at = excluded.attempted_at,
               meta_json = excluded.meta_json""",
        (
            str(customer_id),
            clean_dom,
            str(stage),
            clean_key,
            str(status),
            str(email_found or "").strip().lower(),
            str(provider or "").strip()[:80],
            ts,
            compact_meta,
        ),
    )


def get_attempts(conn, customer_id: str, domain: str) -> list[dict[str, Any]]:
    """Return compact audit entries for (customer_id, domain)."""
    if not _table_exists(conn, "crm_procurement_enrichment_audit"):
        return []
    rows = conn.execute(
        """SELECT customer_id, domain, stage, candidate_key, status,
                  email_found, provider, attempted_at, meta_json
             FROM crm_procurement_enrichment_audit
            WHERE customer_id = ? AND domain = ?""",
        (str(customer_id), str(domain or "").strip().lower()),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta_json") or "{}")
        except (TypeError, ValueError):
            d["meta"] = {}
        out.append(d)
    return out


def get_observed_hunter_pattern(conn, customer_id: str, domain: str) -> str | None:
    """Return EMAIL_TEMPLATES key discovered via Hunter Domain Search, if any."""
    for a in get_attempts(conn, customer_id, domain):
        if a.get("stage") != "domain_b2b":
            continue
        meta = a.get("meta") if isinstance(a.get("meta"), dict) else {}
        tmpl = hunter_pattern_to_template(meta.get("pattern"))
        if tmpl:
            return tmpl
    return None


def _extract_linkedin_url(*texts: Any) -> str | None:
    for t in texts:
        m = _LINKEDIN_IN_RE.search(str(t or ""))
        if m:
            return m.group(0).rstrip(".,;:，。；：）)")
    return None


def _iter_research_raw_hints(queries_json: Any) -> list[dict[str, Any]]:
    try:
        steps = json.loads(queries_json) if isinstance(queries_json, str) else queries_json
    except (TypeError, ValueError):
        return []
    if not isinstance(steps, list):
        return []
    raw: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        cat = str(step.get("category") or "")
        if cat not in ("ai_live_public_source", "carryforward_ai_lead_audit"):
            continue
        for h in step.get("unopened_research_hints") or []:
            if isinstance(h, dict):
                raw.append({
                    "name": h.get("name") or "",
                    "role": h.get("reported_role") or "",
                    "source_url": h.get("source_url") or "",
                    "excerpt": h.get("model_excerpt_for_followup") or "",
                    "source_opened": bool(h.get("source_opened")),
                    "hint_origin": "unopened_research_hints",
                })
        for c in step.get("candidate_dispositions") or []:
            if not isinstance(c, dict):
                continue
            if not str(c.get("name") or "").strip():
                continue
            raw.append({
                "name": c.get("name") or "",
                "role": c.get("reported_role") or "",
                "source_url": c.get("source_url") or "",
                "excerpt": c.get("model_excerpt") or "",
                "source_opened": False,
                "hint_origin": str(c.get("disposition") or "candidate_dispositions"),
            })
    return raw


def _screen_and_score_with_decision(
    *,
    name: str,
    role: str,
    source_url: str,
    excerpt: str,
    heuristic_rank: int | None,
    budget: dict[str, int],
) -> tuple[bool, int | None, float, str]:
    """Screen & score a named candidate with Google Decision 1 (gemini-decision-1).

    Returns (keep, effective_rank, buyer_prob, decision_bucket).
    - Rescues multilingual/factory titles missed by static keyword regexes when
      Decision classifies them as procurement_buyer / rd_technical_formulation /
      owner_ceo_md with buyer_prob >= 0.55.
    - Rejects disguised DPO/privacy/HR/support/non-person/pure-sales noise.
    - Fail-safe: if Decision is unavailable or errors, logs warning + increments
      counter and falls back cleanly to heuristic_rank.
    """
    if budget["used"] >= budget["max"]:
        return (heuristic_rank is not None), heuristic_rank, 0.0, ""
    try:
        import gemini_decision_engine as GDEC
        if not GDEC.available():
            return (heuristic_rank is not None), heuristic_rank, 0.0, ""
        budget["used"] += 1
        _DECISION_STATS["hint_screen_calls"] += 1
        rv = GDEC.classify_contact_role(
            name,
            role,
            page_url=source_url,
            snippet=excerpt[:600],
        )
        if not rv:
            return (heuristic_rank is not None), heuristic_rank, 0.0, ""
        bucket = str(rv.get("role_bucket") or "")
        conf = float(rv.get("role_bucket_confidence") or 0.0)
        buyer_prob = float(rv.get("is_decision_maker_or_buyer_prob") or 0.0)
        if rv.get("reject_as_privacy_or_irrelevant"):
            _DECISION_STATS["hint_rejected_noise"] += 1
            return False, None, buyer_prob, bucket
        if bucket == "commercial_sales" and conf >= 0.80 and buyer_prob <= 0.35:
            _DECISION_STATS["hint_rejected_noise"] += 1
            return False, None, buyer_prob, bucket

        dec_rank = _DECISION_BUCKET_TO_RANK.get(bucket)
        if heuristic_rank is None:
            # Rescue non-English / non-standard buyer, R&D, plant-head, or MD titles
            if dec_rank is not None and conf >= 0.65 and buyer_prob >= 0.55:
                _DECISION_STATS["hint_rescued_multilingual"] += 1
                _DECISION_STATS["hint_rank_scored"] += 1
                return True, dec_rank, buyer_prob, bucket
            return False, None, buyer_prob, bucket

        # Both heuristic and Decision agree candidate is relevant; calibrate rank & score.
        eff_rank = heuristic_rank
        if dec_rank is not None and conf >= 0.80 and dec_rank < eff_rank:
            eff_rank = dec_rank
        _DECISION_STATS["hint_rank_scored"] += 1
        return True, eff_rank, buyer_prob, bucket
    except Exception as exc:
        _DECISION_STATS["hint_decision_errors"] += 1
        logger.warning(
            "procurement_enrichment_hints._screen_and_score_with_decision(%s) failed: %s",
            name,
            exc,
        )
        return (heuristic_rank is not None), heuristic_rank, 0.0, ""


def extract_grounded_named_hints(
    conn,
    customer_id: str,
    *,
    research_row: dict[str, Any] | None = None,
    existing_contacts: list[dict[str, Any]] | None = None,
    max_items: int = MAX_HINTS_PER_CUSTOMER,
    use_decision: bool = True,
) -> list[dict[str, Any]]:
    """Extract deduplicated, Google-Decision-screened & ranked real-person enrichment hints.

    Never returns marketing slogans, sales-only roles, DPOs, or contacts that
    already have a verified email.
    """
    import procurement_b2b_email_finder_service as B2B
    import procurement_email_pattern_qev_service as PQ
    import prospect_procurement_first_v3 as PF
    import quickemailverification_service as QEV

    if research_row is None:
        if not _table_exists(conn, "crm_procurement_research"):
            return []
        row = conn.execute(
            "SELECT * FROM crm_procurement_research WHERE customer_id = ? LIMIT 1",
            (customer_id,),
        ).fetchone()
        research_row = dict(row) if row else None
    if not research_row:
        return []

    if existing_contacts is None:
        existing_contacts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM contacts WHERE customer_id = ? ORDER BY id",
                (customer_id,),
            ).fetchall()
        ]

    by_key_contact: dict[str, dict[str, Any]] = {}
    for c in existing_contacts:
        ck = normalize_candidate_key(c.get("name"))
        if not ck:
            continue
        prev = by_key_contact.get(ck)
        if prev is None or (QEV.normalize(c.get("email")) and not QEV.normalize(prev.get("email"))):
            by_key_contact[ck] = c

    # Deduplicate raw hints first so we never spend redundant Decision calls on the same person.
    pre_candidates: dict[str, dict[str, Any]] = {}
    for item in _iter_research_raw_hints(research_row.get("queries_json")):
        name = " ".join(str(item.get("name") or "").split()).strip()
        role = " ".join(str(item.get("role") or "").split()).strip()
        if not name or PF.is_nonperson_marketing_name(name):
            continue
        if _DPO_OR_PRIVACY_RE.search(role):
            continue
        parsed = PQ.parse_person_name(name)
        if not parsed:
            continue
        ck = f"{parsed[0]}:{parsed[1]}"
        existing = by_key_contact.get(ck)
        if existing and (QEV.normalize(existing.get("email")) or existing.get("is_do_not_send")):
            continue
        h_rank = B2B._multilingual_role_rank({"role": role, "role_class": ""})
        low_role = role.lower()
        explicitly_sales_blocked = any(k in low_role for k in B2B._MULTILINGUAL_SALES_BLOCK)
        if h_rank is None and (not role or explicitly_sales_blocked):
            continue
        prev = pre_candidates.get(ck)
        cand_raw = {
            "candidate_key": ck,
            "name": name,
            "first_name": parsed[0].capitalize(),
            "last_name": parsed[1].capitalize(),
            "role": role,
            "heuristic_rank": h_rank,
            "source_url": str(item.get("source_url") or "").strip(),
            "excerpt": str(item.get("excerpt") or "").strip()[:320],
            "source_opened": bool(item.get("source_opened")),
            "linkedin_url": _extract_linkedin_url(item.get("source_url"), item.get("excerpt")),
            "existing_contact_id": existing["id"] if existing else None,
            "hint_origin": item.get("hint_origin") or "ai_research_hint",
        }
        if prev is None or (
            (cand_raw["heuristic_rank"] if cand_raw["heuristic_rank"] is not None else 9),
            not cand_raw["source_opened"],
        ) < (
            (prev["heuristic_rank"] if prev["heuristic_rank"] is not None else 9),
            not prev["source_opened"],
        ):
            pre_candidates[ck] = cand_raw

    budget = {"used": 0, "max": MAX_DECISION_CALLS_PER_CUSTOMER}
    kept: list[dict[str, Any]] = []
    # Screen heuristic hits first, then unknown multilingual titles (bounded by budget).
    ordered_raw = sorted(
        pre_candidates.values(),
        key=lambda x: (x["heuristic_rank"] is None, x["heuristic_rank"] if x["heuristic_rank"] is not None else 9, x["name"]),
    )
    for raw in ordered_raw:
        h_rank = raw["heuristic_rank"]
        buyer_prob = 0.0
        dec_bucket = ""
        if use_decision:
            keep, eff_rank, buyer_prob, dec_bucket = _screen_and_score_with_decision(
                name=raw["name"],
                role=raw["role"],
                source_url=raw["source_url"],
                excerpt=raw["excerpt"],
                heuristic_rank=h_rank,
                budget=budget,
            )
            if not keep or eff_rank is None:
                continue
        else:
            if h_rank is None:
                continue
            eff_rank = h_rank

        kept.append({
            "candidate_key": raw["candidate_key"],
            "name": raw["name"],
            "first_name": raw["first_name"],
            "last_name": raw["last_name"],
            "role": raw["role"],
            "role_class": B2B._effective_role_class(raw["role"], "", eff_rank),
            "role_rank": eff_rank,
            "decision_buyer_prob": round(buyer_prob, 4),
            "decision_bucket": dec_bucket,
            "source_url": raw["source_url"],
            "excerpt": raw["excerpt"],
            "source_opened": raw["source_opened"],
            "linkedin_url": raw["linkedin_url"],
            "existing_contact_id": raw["existing_contact_id"],
            "hint_origin": raw["hint_origin"],
        })

    ranked = sorted(
        kept,
        key=lambda x: (
            x["role_rank"],
            -float(x.get("decision_buyer_prob") or 0.0),
            not x["source_opened"],
            x["name"],
        ),
    )
    return ranked[:max(1, int(max_items))]


def rank_targets_with_decision(
    targets: list[dict[str, Any]],
    *,
    max_decision_calls: int = MAX_DECISION_CALLS_PER_CUSTOMER,
) -> list[dict[str, Any]]:
    """Use Google Decision 1 to screen & rank a mixed list of contacts + hints for Top-N QEV selection."""
    if not targets:
        return []
    budget = {"used": 0, "max": max(0, int(max_decision_calls))}
    scored: list[dict[str, Any]] = []
    for t in targets:
        # Reuse existing decision score if already computed during hint extraction.
        if t.get("decision_bucket") or float(t.get("decision_buyer_prob") or 0.0) > 0.0:
            scored.append(t)
            continue
        keep, eff_rank, buyer_prob, bucket = _screen_and_score_with_decision(
            name=str(t.get("name") or t.get("contact_name") or ""),
            role=str(t.get("role") or ""),
            source_url=str(t.get("source_url") or ""),
            excerpt=str(t.get("excerpt") or t.get("notes") or "")[:500],
            heuristic_rank=t.get("role_rank"),
            budget=budget,
        )
        if not keep or eff_rank is None:
            continue
        nt = dict(t)
        nt["role_rank"] = eff_rank
        nt["decision_buyer_prob"] = round(buyer_prob, 4)
        nt["decision_bucket"] = bucket
        scored.append(nt)

    scored.sort(
        key=lambda x: (
            int(x.get("role_rank") if x.get("role_rank") is not None else 9),
            -float(x.get("decision_buyer_prob") or 0.0),
            1 if x.get("hint_only") else 0,
            str(x.get("contact_id") or x.get("candidate_key") or ""),
        )
    )
    return scored


def materialize_verified_hint_contact(
    conn,
    customer_id: str,
    *,
    name: str,
    role: str,
    role_class: str,
    role_rank: int,
    email: str,
    source_url: str,
    verify_note: str,
    audit_line: str,
    linkedin_url: str | None = None,
    existing_contact_id: str | None = None,
    stamp: str | None = None,
    actor: str = "procurement_b2b_finder",
) -> str:
    """Create or update a verified contact row ONLY after strict QEV pass.

    Returns the materialized contact_id. Never approves, schedules, or sends email.
    """
    import procurement_email_pattern_qev_service as PQ
    import quickemailverification_service as QEV
    import services as SV

    ts = stamp or now_str()
    clean_email = QEV.normalize(email)
    if not clean_email or "@" not in clean_email:
        raise ValueError("verified_email_required")

    # Dedup against any contact already owning this exact email on the customer.
    dup = conn.execute(
        "SELECT id FROM contacts WHERE customer_id = ? AND LOWER(TRIM(COALESCE(email, ''))) = ? LIMIT 1",
        (customer_id, clean_email),
    ).fetchone()
    if dup:
        return str(dup["id"])

    li_line = f"\nLinkedIn：{linkedin_url}" if linkedin_url else ""
    src_url = str(source_url or "").strip()
    source_str = (
        f"External Agent API:public_procurement_research:{src_url[:240]}"
        if src_url
        else f"External Agent API:public_procurement_research:{actor}"
    )

    if existing_contact_id:
        cur = conn.execute(
            "SELECT id, email, notes, verify_note FROM contacts WHERE id = ? AND customer_id = ?",
            (existing_contact_id, customer_id),
        ).fetchone()
        if cur and not QEV.normalize(cur["email"]):
            old_notes = str(cur["notes"] or "").rstrip()
            new_notes = (old_notes + "\n" + audit_line + (li_line if li_line and linkedin_url.lower() not in old_notes.lower() else "")).strip()
            conn.execute(
                """UPDATE contacts
                      SET email = ?, email_type = 'personal', email_mx = 1,
                          verify_result = '通过', verified_at = ?,
                          verify_note = ?, notes = ?,
                          role = CASE WHEN COALESCE(TRIM(role), '') = '' THEN ? ELSE role END,
                          role_class = CASE WHEN COALESCE(TRIM(role_class), '') IN ('', '商务', '未分类', '未知', '其他') THEN ? ELSE role_class END
                    WHERE id = ? AND COALESCE(TRIM(email), '') = ''""",
                (clean_email, ts, verify_note, new_notes, role, role_class, existing_contact_id),
            )
            PQ.promote_verified_contact(
                conn,
                customer_id,
                existing_contact_id,
                role=role,
                role_class=role_class,
                role_rank=role_rank,
                stamp=ts,
                actor=actor,
            )
            SV.log_change(
                conn, "contacts", existing_contact_id, "email", "", clean_email,
                reason=verify_note, actor=actor,
            )
            _upgrade_procurement_done_if_buyer(conn, customer_id, role_rank, clean_email, ts, actor)
            return str(existing_contact_id)

    cid = IdGen(conn, "contacts", "CON").next()
    note_parts = [
        f"来源：{src_url}" if src_url else "",
        audit_line,
        f"LinkedIn：{linkedin_url}" if linkedin_url else "",
    ]
    full_notes = "\n".join(p for p in note_parts if p).strip()
    conn.execute(
        """INSERT INTO contacts (
               id, customer_id, name, role, role_class, email, email_type,
               is_primary, is_do_not_send, source, verified_at, email_mx,
               verify_result, verify_note, notes
           ) VALUES (?, ?, ?, ?, ?, ?, 'personal', 0, 0, ?, ?, 1, '通过', ?, ?)""",
        (
            cid,
            customer_id,
            name,
            role,
            role_class,
            clean_email,
            source_str,
            ts,
            verify_note,
            full_notes,
        ),
    )
    PQ.promote_verified_contact(
        conn,
        customer_id,
        cid,
        role=role,
        role_class=role_class,
        role_rank=role_rank,
        stamp=ts,
        actor=actor,
    )
    SV.log_change(
        conn, "contacts", cid, "email", "", clean_email,
        reason=f"AI线索经{verify_note}核实建档",
        actor=actor,
    )
    _upgrade_procurement_done_if_buyer(conn, customer_id, role_rank, clean_email, ts, actor)
    return cid


def _upgrade_procurement_done_if_buyer(
    conn,
    customer_id: str,
    role_rank: int,
    email: str,
    stamp: str,
    actor: str,
) -> None:
    import services as SV

    if role_rank > 2 or not _table_exists(conn, "crm_procurement_research"):
        return
    pr_row = conn.execute(
        "SELECT status FROM crm_procurement_research WHERE customer_id = ?",
        (customer_id,),
    ).fetchone()
    if pr_row and pr_row["status"] == "done_no_buyer":
        conn.execute(
            "UPDATE crm_procurement_research SET status = 'done', updated_at = ? "
            "WHERE customer_id = ? AND status = 'done_no_buyer'",
            (stamp, customer_id),
        )
        SV.log_change(
            conn, "crm_procurement_research", customer_id, "status",
            "done_no_buyer", "done",
            reason=f"{actor}实测确认采购/研发直联邮箱({email})",
            actor=actor,
        )


def enrichment_pending_summary(
    conn,
    customer_id: str,
    domain: str | None,
    research_row: dict[str, Any] | None,
    contacts: list[dict[str, Any]],
    *,
    b2b_configured: bool,
    qev_configured: bool,
) -> dict[str, Any]:
    """Check whether B2B / Pattern+QEV enrichment is still pending before info@ fallback.

    Returns compact status dict; fail-open (pending=False) when neither B2B nor
    QEV provider is configured so offline tests/deployments never stall.
    """
    import procurement_b2b_email_finder_service as B2B
    import procurement_email_pattern_qev_service as PQ
    import quickemailverification_service as QEV

    clean_dom = PQ._clean_domain(domain)
    if not clean_dom or (not b2b_configured and not qev_configured):
        return {
            "pending": False,
            "reason": "enrichment_not_applicable",
            "unattempted_domain_b2b": False,
            "unattempted_named_count": 0,
        }

    attempts = get_attempts(conn, customer_id, clean_dom)
    attempted_pairs = {(a["stage"], a["candidate_key"]) for a in attempts}
    domain_b2b_done = ("domain_b2b", "*") in attempted_pairs
    is_catchall = PQ._domain_cached_accept_all(conn, clean_dom)

    if b2b_configured and not domain_b2b_done:
        return {
            "pending": True,
            "reason": "domain_b2b_pending",
            "unattempted_domain_b2b": True,
            "unattempted_named_count": 0,
        }

    # Collect top named buyer/R&D/exec leads without email from contacts + grounded hints.
    named_targets: dict[str, dict[str, Any]] = {}
    for c in contacts:
        if QEV.normalize(c.get("email")) or c.get("is_do_not_send"):
            continue
        ck = normalize_candidate_key(c.get("name"))
        if not ck:
            continue
        rank = B2B._multilingual_role_rank(c)
        if rank is None:
            continue
        notes = str(c.get("notes") or "")
        named_targets[ck] = {
            "candidate_key": ck,
            "role_rank": rank,
            "b2b_done": (B2B.B2B_FINDER_MARKER in notes) or (("person_b2b", ck) in attempted_pairs),
            "pattern_done": (PQ.INFERRED_MARKER in notes) or (("pattern_qev", ck) in attempted_pairs),
        }

    for h in extract_grounded_named_hints(
        conn,
        customer_id,
        research_row=research_row,
        existing_contacts=contacts,
        max_items=MAX_HINTS_PER_CUSTOMER,
        use_decision=False,
    ):
        ck = h["candidate_key"]
        if ck in named_targets:
            continue
        named_targets[ck] = {
            "candidate_key": ck,
            "role_rank": h["role_rank"],
            "b2b_done": ("person_b2b", ck) in attempted_pairs,
            "pattern_done": ("pattern_qev", ck) in attempted_pairs,
        }

    top_targets = sorted(named_targets.values(), key=lambda x: (x["role_rank"], x["candidate_key"]))[:MAX_FALLBACK_GATE_TARGETS]
    if is_catchall or not top_targets:
        return {
            "pending": False,
            "reason": "catchall_or_no_named_targets" if is_catchall else "no_named_targets_after_domain_b2b",
            "unattempted_domain_b2b": False,
            "unattempted_named_count": 0,
        }

    unattempted_b2b = [t for t in top_targets if b2b_configured and not t["b2b_done"]]
    if unattempted_b2b:
        return {
            "pending": True,
            "reason": "person_b2b_pending",
            "unattempted_domain_b2b": False,
            "unattempted_named_count": len(unattempted_b2b),
        }

    unattempted_pattern = [t for t in top_targets if qev_configured and not t["pattern_done"]]
    if unattempted_pattern:
        return {
            "pending": True,
            "reason": "pattern_qev_pending",
            "unattempted_domain_b2b": False,
            "unattempted_named_count": len(unattempted_pattern),
        }

    return {
        "pending": False,
        "reason": "enrichment_exhausted",
        "unattempted_domain_b2b": False,
        "unattempted_named_count": 0,
    }
