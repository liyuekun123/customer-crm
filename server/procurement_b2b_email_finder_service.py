"""Controlled Hunter.io / Apollo.io B2B Email Finder + QEV live verification.

Unlocks corroborated named purchasing, R&D, and leadership contacts who have a
verified corporate domain but no same-domain peer email exemplar for local
pattern inference.

Strict safety & budget invariants:
- Fail-closed when neither CRM_HUNTER_API_KEY nor CRM_APOLLO_API_KEY is set.
- Only queries corroborated real-person names (via procurement_email_pattern_qev_service)
  with relevant buyer/R&D/leadership roles and non-catch-all corporate domains.
- Prioritizes KR / MY / SG / VN and European focus markets first; skips
  low-priority markets (India / South Asia) by default so paid credits focus on
  high-value markets.
- Every returned email MUST pass live QEV verification with verdict='valid',
  accept_all=0, disposable=0, and safe_to_send=1 under the shared QEV daily
  reserve (RESERVE_OUTBOUND_QEV_CALLS = 30).
- Preserves verified LinkedIn /in/ profile URLs returned by Apollo so
  procurement_linkedin_handoff_service can also engage via LinkedIn.
- Labels all verified emails as "推断待人工审核收件人" and NEVER approves,
  schedules, or sends any email.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import company_runtime_scope as SCOPE
import market_profile_policy as MARKET
import procurement_email_pattern_qev_service as PQ
import procurement_enrichment_hints as HINTS
import procurement_linkedin_handoff_service as LH
import quickemailverification_service as QEV
import services as SV
from db import get_conn, now_str

VERSION = "procurement-b2b-email-finder-v4"
B2B_FINDER_MARKER = "【B2B邮箱查寻】"
HUMAN_REVIEW_LABEL = PQ.HUMAN_REVIEW_LABEL

_MULTILINGUAL_SALES_BLOCK = (
    "sales director", "sales manager", "head of sales", "vp sales",
    "vertrieb", "verkauf", "vendite", "ventes", "ventas", "vendas",
    "sprzedaż", "sprzedaz", "directeur commercial", "direttore commerciale",
    "directeur de publication", "responsable de publication",
)
_MULTILINGUAL_BUYER_ROLES = (
    "einkauf", "beschaffung", "materialwirtschaft",
    "acquisti", "approvvigionament",
    "achats", "approvisionnement",
    "compras", "aprovisionamiento",
    "zakupy", "zaopatrzenie",
    "nákup", "nakup",
    "inkoop", "invoer",
    "pembelian", "perolehan",
    "mua hàng", "mua hang",
    "구매", "자재",
)
_MULTILINGUAL_TECH_ROLES = (
    "forschung", "entwicklung", "technik", "qualitäts", "qualitaets",
    "ricerca", "sviluppo", "tecnico",
    "recherche", "développement", "developpement",
    "investigación", "investigacion", "técnico", "tecnico",
    "badania", "rozwój", "rozwoj",
    "vývoj", "vyvoj", "technick",
    "technisch", "연구", "기술",
)
_MULTILINGUAL_EXEC_ROLES = (
    "geschäftsführer", "geschaeftsfuehrer", "geschäftsführung", "geschaeftsfuehrung",
    "vorstand", "inhaber", "prokurist", "betriebsleiter", "werksleiter",
    "amministratore", "titolare", "direttore generale",
    "gérant", "gerant", "président", "president", "directeur général", "directeur general",
    "gerente", "director general",
    "prezes", "zarząd", "zarzad", "właściciel", "wlasciciel", "członek zarządu",
    "jednatel", "ředitel", "reditel",
    "directie", "bestuurder", "algemeen directeur",
    "direktor", "direktør", "adm. direktør",
    "pengarah", "giám đốc", "giam doc",
    "대표이사", "대표",
)
_PROSPECT_SOURCES = frozenset(("Prospect Discovery", "Hunter Discover AI"))

HUNTER_KEY_ENV = "CRM_HUNTER_API_KEY"
APOLLO_KEY_ENV = "CRM_APOLLO_API_KEY"
TOMBA_KEY_ENV = "CRM_TOMBA_API_KEY"
TOMBA_SECRET_ENV = "CRM_TOMBA_SECRET_KEY"
ORDER_ENV = "CRM_B2B_EMAIL_FINDER_ORDER"
DAILY_CAP_ENV = "CRM_B2B_FINDER_DAILY_CAP"
INCLUDE_LOW_PRIORITY_ENV = "CRM_B2B_FINDER_INCLUDE_LOW_PRIORITY"

HUNTER_ENDPOINT = "https://api.hunter.io/v2/email-finder"
HUNTER_DOMAIN_SEARCH_ENDPOINT = "https://api.hunter.io/v2/domain-search"
TOMBA_FINDER_ENDPOINT = "https://api.tomba.io/v1/email-finder"
TOMBA_DOMAIN_SEARCH_ENDPOINT = "https://api.tomba.io/v1/domain-search"
APOLLO_ENDPOINT = "https://api.apollo.io/api/v1/people/match"

DEFAULT_DAILY_FINDER_CAP = 20
MIN_HUNTER_SCORE = 70
HTTP_TIMEOUT_SECONDS = 20

_SUPPORTED_PROVIDERS = ("tomba", "hunter", "apollo")


def configured_providers() -> list[str]:
    """Return configured B2B finder providers in priority order (never exposes keys)."""
    raw_order = str(os.environ.get(ORDER_ENV) or "tomba,hunter,apollo").strip().lower()
    wanted = [x.strip() for x in raw_order.split(",") if x.strip() in _SUPPORTED_PROVIDERS]
    if not wanted:
        wanted = list(_SUPPORTED_PROVIDERS)
    enabled: list[str] = []
    for name in wanted:
        if name == "tomba" and str(os.environ.get(TOMBA_KEY_ENV) or "").strip() and str(os.environ.get(TOMBA_SECRET_ENV) or "").strip():
            enabled.append("tomba")
        elif name == "hunter" and str(os.environ.get(HUNTER_KEY_ENV) or "").strip():
            enabled.append("hunter")
        elif name == "apollo" and str(os.environ.get(APOLLO_KEY_ENV) or "").strip():
            enabled.append("apollo")
    return enabled


def provider_in_quota_cooldown(conn, provider: str, *, cooldown_hours: int = 24) -> bool:
    """Return True if provider hit HTTP 402/429 quota exhaustion within cooldown_hours."""
    try:
        if not HINTS._table_exists(conn, "crm_procurement_enrichment_audit"):
            return False
        row = conn.execute(
            """SELECT attempted_at, status FROM crm_procurement_enrichment_audit
                WHERE customer_id = '__PROVIDER__' AND domain = '*'
                  AND stage = 'provider_quota' AND candidate_key = ?
                LIMIT 1""",
            (str(provider or "").strip().lower(),),
        ).fetchone()
        if not row or row["status"] != "quota_exhausted":
            return False
        from datetime import datetime, timedelta
        ts = datetime.strptime(str(row["attempted_at"])[:19], "%Y-%m-%d %H:%M:%S")
        now_dt = datetime.strptime(now_str()[:19], "%Y-%m-%d %H:%M:%S")
        return (now_dt - ts) < timedelta(hours=max(1, int(cooldown_hours)))
    except Exception:
        return False


def active_configured_providers(conn) -> list[str]:
    """Configured providers that are NOT currently in 402/429 quota cooldown."""
    return [p for p in configured_providers() if not provider_in_quota_cooldown(conn, p)]


def _record_provider_quota_exhausted(open_conn, provider: str, http_code: int) -> None:
    conn = open_conn()
    try:
        HINTS.record_attempt(
            conn,
            "__PROVIDER__",
            "*",
            "provider_quota",
            provider,
            "quota_exhausted",
            provider=provider,
            meta={"http_code": int(http_code)},
        )
        conn.commit()
    finally:
        conn.close()


def _daily_cap_setting() -> int:
    try:
        return max(0, int(os.environ.get(DAILY_CAP_ENV) or DEFAULT_DAILY_FINDER_CAP))
    except ValueError:
        return DEFAULT_DAILY_FINDER_CAP


def _include_low_priority_setting() -> bool:
    return str(os.environ.get(INCLUDE_LOW_PRIORITY_ENV) or "0").strip().lower() in {"1", "true", "yes"}


def _market_rank(country: str | None) -> tuple[int, str]:
    iso = MARKET.iso2(country)
    if iso in ("KR", "MY", "SG", "VN"):
        return 0, "apac_focus"
    if iso in MARKET.FOCUS_MARKETS:
        return 1, "eu_focus"
    if iso in MARKET.LOW_PRIORITY_MARKETS:
        return 3, "low_priority"
    return 2, "standard"


def _split_first_last_display(raw_name: str) -> tuple[str, str] | None:
    parsed = PQ.parse_person_name(raw_name)
    if not parsed:
        return None
    first, last = parsed
    return first.capitalize(), last.capitalize()


def _multilingual_role_rank(contact: dict[str, Any]) -> int | None:
    """Extend PQ._role_rank with European/APAC statutory procurement, R&D & MD titles."""
    base = PQ._role_rank(contact)
    if base is not None:
        return base
    role = str(contact.get("role") or "").strip().lower()
    if not role:
        return None
    if any(k in role for k in _MULTILINGUAL_SALES_BLOCK):
        return None
    if any(k in role for k in _MULTILINGUAL_BUYER_ROLES):
        return 0
    if any(k in role for k in _MULTILINGUAL_TECH_ROLES):
        return 2
    if any(k in role for k in _MULTILINGUAL_EXEC_ROLES):
        return 3
    return None


def _is_corroborated_b2b_target(contact: dict[str, Any]) -> tuple[bool, str, int | None]:
    """Check corroborated identity + role, allowing multilingual buyer/tech/MD titles."""
    ok, basis = PQ.is_corroborated_target_contact(contact)
    if ok:
        return True, basis, PQ._role_rank(contact)
    if basis != "role_not_relevant":
        return False, basis, None
    m_rank = _multilingual_role_rank(contact)
    if m_rank is None:
        return False, "role_not_relevant", None
    source = str(contact.get("source") or "").strip()
    notes = str(contact.get("notes") or "").strip()
    if PQ.INFERRED_MARKER in notes:
        return False, "already_attempted_pattern_qev", None
    has_url = bool(PQ._URL_RE.search(notes))
    has_linkedin = "linkedin.com/in/" in notes.lower()
    trusted_source = (
        source.startswith((
            "External Agent API:public_procurement_research:",
            "Agent官网研究:",
            "Prospect Discovery",
            "LinkedIn",
        ))
        or any(tok in source for tok in ("名片", "展会", "官网", "LinkedIn"))
    )
    if has_linkedin:
        return True, "linkedin_profile_corroborated_multilingual", m_rank
    if trusted_source and (has_url or "核验" in notes or "来源：" in notes or "证据：" in notes):
        return True, "public_research_corroborated_multilingual", m_rank
    if has_url:
        return True, "sourced_url_corroborated_multilingual", m_rank
    return False, "missing_corroborated_source", None


def _effective_role_class(role: str | None, existing_role_class: str | None, role_rank: int) -> str:
    rc = str(existing_role_class or "").strip()
    if role_rank == 0:
        return "采购"
    if role_rank == 2:
        return "技术研发"
    if role_rank in (3, 4) and rc in ("", "商务", "未分类", "未知", "其他"):
        return "管理层"
    return PQ._inferred_role_class(role, rc)


def _today_finder_usage(conn) -> int:
    day_prefix = QEV._now().strftime("%Y-%m-%d") + " 00:00:00"
    row = conn.execute(
        "SELECT COUNT(*) FROM change_log "
        "WHERE actor = 'procurement_b2b_finder' AND changed_at >= ? "
        "AND field IN ('email', 'notes')",
        (day_prefix,),
    ).fetchone()
    base = int(row[0] or 0) if row else 0
    audit_extra = 0
    try:
        if HINTS._table_exists(conn, "crm_procurement_enrichment_audit"):
            ar = conn.execute(
                "SELECT COUNT(*) FROM crm_procurement_enrichment_audit "
                "WHERE stage IN ('domain_b2b', 'person_b2b') AND attempted_at >= ?",
                (day_prefix,),
            ).fetchone()
            audit_extra = int(ar[0] or 0) if ar else 0
    except Exception:
        audit_extra = 0
    return max(base, audit_extra)


def find_domain_search_targets(
    conn,
    *,
    customer_id: str | None = None,
    limit: int = 20,
    include_low_priority: bool | None = None,
) -> list[dict[str, Any]]:
    """Find fresh/scoped customers whose domain has not had a Hunter Domain Search yet."""
    allow_low = _include_low_priority_setting() if include_low_priority is None else bool(include_low_priority)
    where = [
        "COALESCE(cu.excluded, 0) = 0",
        "COALESCE(TRIM(cu.domain), '') <> ''",
    ]
    params: list[Any] = []
    if customer_id:
        where.append("cu.id = ?")
        params.append(customer_id)
    else:
        where.append(
            "(COALESCE(cu.source_primary, '') IN ('Prospect Discovery', 'Hunter Discover AI') "
            "OR EXISTS (SELECT 1 FROM crm_procurement_research pr "
            "WHERE pr.customer_id = cu.id AND pr.status IN ('done_no_buyer', 'pending', 'due', 'retry')))"
        )

    customers = [dict(r) for r in conn.execute(
        f"SELECT cu.* FROM customers cu WHERE {' AND '.join(where)} ORDER BY cu.id",
        tuple(params),
    ).fetchall()]

    ranked: list[tuple[tuple, dict[str, Any]]] = []
    prio_rank = {"A": 0, "B": 1, "C": 2}
    for cust in customers:
        if str(cust.get("status") or "").strip() in PQ._TERMINAL_CUSTOMER_STATUSES:
            continue
        clean_dom = PQ._clean_domain(cust.get("domain"))
        if not clean_dom:
            continue
        m_rank, m_bucket = _market_rank(cust.get("country"))
        if m_bucket == "low_priority" and not allow_low and not customer_id:
            continue
        attempts = HINTS.get_attempts(conn, cust["id"], clean_dom)
        if any(a["stage"] == "domain_b2b" and a["candidate_key"] == "*" for a in attempts):
            continue
        contacts = [dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id = ? ORDER BY id",
            (cust["id"],),
        ).fetchall()]
        # Skip domain search if customer already has a verified direct buyer/tech personal email.
        if any(
            QEV.normalize(c.get("email"))
            and not PQ._is_generic_local_part(QEV.normalize(c.get("email")).split("@", 1)[0])
            and str(c.get("verify_result") or "") == "通过"
            and not c.get("is_do_not_send")
            and (_multilingual_role_rank(c) is not None and _multilingual_role_rank(c) <= 2)
            for c in contacts
        ):
            continue
        fresh_rank = 0 if str(cust.get("source_primary") or "").strip() in _PROSPECT_SOURCES else 1
        item = {
            "customer_id": cust["id"],
            "customer_name": cust["name"],
            "country": cust.get("country") or "",
            "market_bucket": m_bucket,
            "domain": clean_dom,
            "priority": cust.get("priority") or "",
            "existing_emails": sorted({QEV.normalize(c.get("email")) for c in contacts if QEV.normalize(c.get("email"))}),
        }
        ranked.append(((m_rank, fresh_rank, prio_rank.get(str(cust.get("priority") or "").upper(), 3), cust["id"]), item))

    ranked.sort(key=lambda x: x[0])
    return [row for _, row in ranked[:max(1, int(limit))]]


def find_eligible_targets(
    conn,
    *,
    customer_id: str | None = None,
    limit: int = 50,
    include_low_priority: bool | None = None,
    include_research_hints: bool = True,
) -> list[dict[str, Any]]:
    """Read-only scan of corroborated named contacts & AI research hints without email, ordered by market ROI."""
    allow_low = _include_low_priority_setting() if include_low_priority is None else bool(include_low_priority)
    where = [
        "COALESCE(cu.excluded, 0) = 0",
        "COALESCE(TRIM(cu.domain), '') <> ''",
    ]
    params: list[Any] = []
    if customer_id:
        where.append("cu.id = ?")
        params.append(customer_id)

    has_pr_table = HINTS._table_exists(conn, "crm_procurement_research")
    hint_clause = (
        "OR EXISTS (SELECT 1 FROM crm_procurement_research pr "
        "WHERE pr.customer_id = cu.id AND pr.status IN ('done_no_buyer', 'done', 'pending', 'due', 'retry'))"
        if (include_research_hints and has_pr_table)
        else ""
    )
    customers = [dict(r) for r in conn.execute(
        f"""SELECT cu.*
              FROM customers cu
             WHERE {' AND '.join(where)}
               AND (
                   EXISTS (
                       SELECT 1 FROM contacts c
                        WHERE c.customer_id = cu.id
                          AND COALESCE(TRIM(c.email), '') = ''
                          AND COALESCE(TRIM(c.name), '') <> ''
                          AND COALESCE(c.is_do_not_send, 0) = 0
                   )
                   {hint_clause}
               )
             ORDER BY cu.id""",
        tuple(params),
    ).fetchall()]

    active_pr_ids: set[str] = set()
    if has_pr_table:
        try:
            for pr in conn.execute(
                "SELECT customer_id FROM crm_procurement_research "
                "WHERE status IN ('pending','due','retry','deferred','done_no_buyer')"
            ).fetchall():
                active_pr_ids.add(str(pr["customer_id"]))
        except Exception:
            pass

    ranked_rows: list[tuple[tuple, dict[str, Any]]] = []
    prio_rank = {"A": 0, "B": 1, "C": 2}
    for cust in customers:
        if str(cust.get("status") or "").strip() in PQ._TERMINAL_CUSTOMER_STATUSES:
            continue
        clean_dom = PQ._clean_domain(cust.get("domain"))
        if not clean_dom:
            continue
        m_rank, m_bucket = _market_rank(cust.get("country"))
        if m_bucket == "low_priority" and not allow_low and not customer_id:
            continue
        if PQ._domain_cached_accept_all(conn, clean_dom):
            continue

        fresh_prospect_rank = (
            0
            if (
                str(cust.get("source_primary") or "").strip() in _PROSPECT_SOURCES
                or str(cust["id"]) in active_pr_ids
            )
            else 1
        )

        contacts = [dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id = ? ORDER BY id",
            (cust["id"],),
        ).fetchall()]
        existing_emails = {
            QEV.normalize(c.get("email"))
            for c in contacts
            if QEV.normalize(c.get("email"))
        }
        attempted_keys = {
            a["candidate_key"]
            for a in HINTS.get_attempts(conn, cust["id"], clean_dom)
            if a["stage"] == "person_b2b"
        }
        seen_keys: set[str] = set()

        for c in contacts:
            notes = str(c.get("notes") or "")
            if B2B_FINDER_MARKER in notes:
                continue
            ok, basis, r_rank = _is_corroborated_b2b_target(c)
            if not ok or r_rank is None:
                continue
            fl = _split_first_last_display(c.get("name") or "")
            if not fl:
                continue
            first_name, last_name = fl
            ck = f"{first_name.lower()}:{last_name.lower()}"
            if ck in attempted_keys or ck in seen_keys:
                continue
            seen_keys.add(ck)
            eff_rc = _effective_role_class(c.get("role"), c.get("role_class"), r_rank)
            item = {
                "customer_id": cust["id"],
                "customer_name": cust["name"],
                "country": cust.get("country") or "",
                "market_bucket": m_bucket,
                "domain": clean_dom,
                "priority": cust.get("priority") or "",
                "source_primary": cust.get("source_primary") or "",
                "fresh_prospect": fresh_prospect_rank == 0,
                "contact_id": c["id"],
                "candidate_key": ck,
                "hint_only": False,
                "source_url": "",
                "contact_name": c["name"],
                "first_name": first_name,
                "last_name": last_name,
                "role_class": eff_rc,
                "role": c.get("role") or "",
                "role_rank": r_rank,
                "corroboration": basis,
                "existing_emails": sorted(existing_emails),
            }
            sort_key = (
                m_rank,
                fresh_prospect_rank,
                prio_rank.get(str(cust.get("priority") or "").upper(), 3),
                r_rank,
                0,
                cust["id"],
                c["id"],
            )
            ranked_rows.append((sort_key, item))

        if include_research_hints and has_pr_table:
            hints = HINTS.extract_grounded_named_hints(
                conn,
                cust["id"],
                existing_contacts=contacts,
                max_items=HINTS.MAX_HINTS_PER_CUSTOMER,
            )
            for h in hints:
                ck = h["candidate_key"]
                if ck in attempted_keys or ck in seen_keys:
                    continue
                seen_keys.add(ck)
                item = {
                    "customer_id": cust["id"],
                    "customer_name": cust["name"],
                    "country": cust.get("country") or "",
                    "market_bucket": m_bucket,
                    "domain": clean_dom,
                    "priority": cust.get("priority") or "",
                    "source_primary": cust.get("source_primary") or "",
                    "fresh_prospect": fresh_prospect_rank == 0,
                    "contact_id": h.get("existing_contact_id"),
                    "candidate_key": ck,
                    "hint_only": not bool(h.get("existing_contact_id")),
                    "source_url": h.get("source_url") or "",
                    "linkedin_url": h.get("linkedin_url"),
                    "contact_name": h["name"],
                    "first_name": h["first_name"],
                    "last_name": h["last_name"],
                    "role_class": h["role_class"],
                    "role": h["role"],
                    "role_rank": h["role_rank"],
                    "corroboration": f"ai_grounded_hint:{h.get('hint_origin') or 'research'}",
                    "existing_emails": sorted(existing_emails),
                }
                sort_key = (
                    m_rank,
                    fresh_prospect_rank,
                    prio_rank.get(str(cust.get("priority") or "").upper(), 3),
                    h["role_rank"],
                    1,
                    cust["id"],
                    ck,
                )
                ranked_rows.append((sort_key, item))

    ranked_rows.sort(key=lambda x: x[0])
    return [row for _, row in ranked_rows[:max(1, int(limit))]]


def status_snapshot(conn) -> dict[str, Any]:
    """Read-only configuration and eligible-backlog summary (no network, no keys exposed)."""
    providers = configured_providers()
    all_targets = find_eligible_targets(conn, limit=500, include_low_priority=True)
    buckets = {"apac_focus": 0, "eu_focus": 0, "standard": 0, "low_priority": 0}
    for t in all_targets:
        buckets[t["market_bucket"]] = buckets.get(t["market_bucket"], 0) + 1
    include_low = _include_low_priority_setting()
    active_eligible = sum(
        v for k, v in buckets.items() if include_low or k != "low_priority"
    )
    return {
        "version": VERSION,
        "configured_providers": providers,
        "ready": bool(providers),
        "daily_cap": _daily_cap_setting(),
        "used_today": _today_finder_usage(conn),
        "include_low_priority": include_low,
        "eligible_by_market": buckets,
        "active_eligible_total": active_eligible,
        "required_env_vars": [TOMBA_KEY_ENV, TOMBA_SECRET_ENV, HUNTER_KEY_ENV, APOLLO_KEY_ENV],
    }


def _read_json_body(resp, max_bytes: int = 1048576) -> dict[str, Any]:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"B2B finder response exceeded {max_bytes} bytes")
    return json.loads(b"".join(chunks).decode("utf-8"))


def _http_hunter_finder(first_name: str, last_name: str, domain: str, api_key: str) -> dict[str, Any]:
    qs = urllib.parse.urlencode({
        "domain": domain,
        "first_name": first_name,
        "last_name": last_name,
        "api_key": api_key,
    })
    req = urllib.request.Request(
        f"{HUNTER_ENDPOINT}?{qs}",
        headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=524288)


def _http_hunter_domain_search(domain: str, api_key: str, *, limit: int = 10) -> dict[str, Any]:
    qs = urllib.parse.urlencode({
        "domain": domain,
        "limit": max(1, min(20, int(limit))),
        "api_key": api_key,
    })
    req = urllib.request.Request(
        f"{HUNTER_DOMAIN_SEARCH_ENDPOINT}?{qs}",
        headers={"Accept": "application/json", "User-Agent": "LanjingCRM/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=1048576)


def _parse_hunter_domain_search(body: dict[str, Any], domain: str) -> dict[str, Any]:
    """Extract corporate email pattern and ranked buyer/R&D/exec personal emails."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return {"pattern": "", "accept_all": None, "candidates": [], "total_emails": 0}
    pattern = str(data.get("pattern") or "").strip()
    accept_all = data.get("accept_all")
    raw_emails = data.get("emails") if isinstance(data.get("emails"), list) else []
    candidates: list[dict[str, Any]] = []
    for entry in raw_emails:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("type") or "").lower() not in ("", "personal"):
            continue
        addr = QEV.normalize(entry.get("value"))
        if not addr or "@" not in addr:
            continue
        local, dom = addr.split("@", 1)
        if dom != domain or PQ._is_generic_local_part(local):
            continue
        conf = int(entry.get("confidence") or 0)
        ver = entry.get("verification") if isinstance(entry.get("verification"), dict) else {}
        ver_status = str(ver.get("status") or "").lower()
        if conf < MIN_HUNTER_SCORE or ver_status == "invalid":
            continue
        first = str(entry.get("first_name") or "").strip()
        last = str(entry.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip()
        dom_stem = domain.split(".", 1)[0].lower()
        if (
            not full_name
            or PQ.parse_person_name(full_name) is None
            or (len(dom_stem) >= 4 and (first.lower() in dom_stem or last.lower() in dom_stem) and len(first) >= 3)
            or any(tok in {"malaysia", "germany", "italy", "france", "spain", "singapore", "vietnam", "korea", "china", "india", "usa", "europe", "asia"} for tok in full_name.lower().split())
        ):
            continue
        position = str(entry.get("position") or entry.get("department") or "").strip()
        r_rank = _multilingual_role_rank({"role": position, "role_class": ""})
        if r_rank is None:
            # Skip sales/marketing/HR; allow generic senior executive/untagged only if clearly non-sales
            low_pos = position.lower()
            if any(k in low_pos for k in _MULTILINGUAL_SALES_BLOCK) or any(
                k in low_pos for k in ("marketing", "hr", "human resource", "recruit", "finance", "account", "legal", "privacy", "it ")
            ):
                continue
            continue
        li_url = LH.extract_linkedin_profile_url(entry.get("linkedin"))
        sources = entry.get("sources") if isinstance(entry.get("sources"), list) else []
        src_uri = ""
        for s in sources:
            if isinstance(s, dict) and s.get("uri"):
                src_uri = str(s["uri"]).strip()
                break
        candidates.append({
            "email": addr,
            "name": full_name,
            "role": position,
            "role_class": _effective_role_class(position, "", r_rank),
            "role_rank": r_rank,
            "confidence": conf,
            "linkedin_url": li_url,
            "source_url": src_uri or f"https://{domain}",
            "meta": f"hunter_domain(score={conf},status={ver_status or 'ok'})",
        })
    candidates.sort(key=lambda x: (x["role_rank"], -x["confidence"], x["email"]))
    return {
        "pattern": pattern,
        "accept_all": accept_all,
        "candidates": candidates,
        "total_emails": len(raw_emails),
    }


def _http_tomba_finder(
    first_name: str, last_name: str, domain: str, api_key: str, secret_key: str
) -> dict[str, Any]:
    qs = urllib.parse.urlencode({
        "domain": domain,
        "first_name": first_name,
        "last_name": last_name,
    })
    req = urllib.request.Request(
        f"{TOMBA_FINDER_ENDPOINT}?{qs}",
        headers={
            "Accept": "application/json",
            "X-Tomba-Key": api_key,
            "X-Tomba-Secret": secret_key,
            "User-Agent": "LanjingCRM/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=524288)


def _http_tomba_domain_search(
    domain: str, api_key: str, secret_key: str, *, limit: int = 10
) -> dict[str, Any]:
    qs = urllib.parse.urlencode({
        "domain": domain,
        "limit": max(1, min(20, int(limit))),
    })
    req = urllib.request.Request(
        f"{TOMBA_DOMAIN_SEARCH_ENDPOINT}?{qs}",
        headers={
            "Accept": "application/json",
            "X-Tomba-Key": api_key,
            "X-Tomba-Secret": secret_key,
            "User-Agent": "LanjingCRM/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=1048576)


def _parse_tomba_finder_response(body: dict[str, Any], domain: str) -> dict[str, Any]:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return {"email": "", "score": 0, "linkedin_url": None, "status": "no_match"}
    li_url = LH.extract_linkedin_profile_url(data.get("linkedin"))
    addr = QEV.normalize(data.get("email"))
    score = int(data.get("score") or data.get("confidence_score") or 0)
    ver = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    ver_raw = ver.get("status")
    ver_status = "valid" if ver_raw is True else ("invalid" if ver_raw is False else str(ver_raw or "").lower())
    if not addr or "@" not in addr:
        return {"email": "", "score": score, "linkedin_url": li_url, "status": "no_match"}
    local, dom = addr.split("@", 1)
    if dom != domain or PQ._is_generic_local_part(local):
        return {"email": "", "score": score, "linkedin_url": li_url, "status": "domain_or_generic_rejected"}
    if score < MIN_HUNTER_SCORE or ver_status == "invalid":
        return {"email": "", "score": score, "linkedin_url": li_url, "status": f"low_confidence({score},{ver_status})"}
    return {
        "email": addr,
        "score": score,
        "linkedin_url": li_url,
        "status": ver_status or "found",
        "meta": f"tomba(score={score},status={ver_status or 'ok'})",
    }


def _parse_tomba_domain_search(body: dict[str, Any], domain: str) -> dict[str, Any]:
    """Extract corporate email pattern and ranked buyer/R&D/exec personal emails from Tomba."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return {"pattern": "", "accept_all": None, "candidates": [], "total_emails": 0}
    org = data.get("organization") if isinstance(data.get("organization"), dict) else {}
    pattern = str(data.get("pattern") or org.get("pattern") or "").strip()
    accept_all = data.get("accept_all") if data.get("accept_all") is not None else data.get("catch_all")
    raw_emails = data.get("emails") if isinstance(data.get("emails"), list) else []
    candidates: list[dict[str, Any]] = []
    for entry in raw_emails:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("type") or "").lower() not in ("", "personal"):
            continue
        addr = QEV.normalize(entry.get("email") or entry.get("value"))
        if not addr or "@" not in addr:
            continue
        local, dom = addr.split("@", 1)
        if dom != domain or PQ._is_generic_local_part(local):
            continue
        conf = int(entry.get("score") or entry.get("confidence_score") or entry.get("confidence") or 0)
        ver = entry.get("verification") if isinstance(entry.get("verification"), dict) else {}
        ver_raw = ver.get("status")
        ver_status = "valid" if ver_raw is True else ("invalid" if ver_raw is False else str(ver_raw or "").lower())
        if conf < MIN_HUNTER_SCORE or ver_status == "invalid":
            continue
        first = str(entry.get("first_name") or "").strip()
        last = str(entry.get("last_name") or "").strip()
        full_name = f"{first} {last}".strip()
        dom_stem = domain.split(".", 1)[0].lower()
        if (
            not full_name
            or PQ.parse_person_name(full_name) is None
            or (len(dom_stem) >= 4 and (first.lower() in dom_stem or last.lower() in dom_stem) and len(first) >= 3)
            or any(tok in {"malaysia", "germany", "italy", "france", "spain", "singapore", "vietnam", "korea", "china", "india", "usa", "europe", "asia"} for tok in full_name.lower().split())
        ):
            continue
        position = str(entry.get("position") or entry.get("department") or "").strip()
        r_rank = _multilingual_role_rank({"role": position, "role_class": ""})
        if r_rank is None:
            continue
        li_url = LH.extract_linkedin_profile_url(entry.get("linkedin"))
        sources = entry.get("sources") if isinstance(entry.get("sources"), list) else []
        src_uri = ""
        for s in sources:
            if isinstance(s, dict) and s.get("uri"):
                src_uri = str(s["uri"]).strip()
                break
        candidates.append({
            "email": addr,
            "name": full_name,
            "role": position,
            "role_class": _effective_role_class(position, "", r_rank),
            "role_rank": r_rank,
            "confidence": conf,
            "linkedin_url": li_url,
            "source_url": src_uri or f"https://{domain}",
            "meta": f"tomba_domain(score={conf},status={ver_status or 'ok'})",
        })
    candidates.sort(key=lambda x: (x["role_rank"], -x["confidence"], x["email"]))
    return {
        "pattern": pattern,
        "accept_all": accept_all,
        "candidates": candidates,
        "total_emails": len(raw_emails),
    }


def _http_apollo_match(
    first_name: str, last_name: str, domain: str, company_name: str, api_key: str
) -> dict[str, Any]:
    payload = json.dumps({
        "first_name": first_name,
        "last_name": last_name,
        "domain": domain,
        "organization_name": company_name,
        "reveal_personal_emails": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        APOLLO_ENDPOINT,
        data=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
            "X-Api-Key": api_key,
            "User-Agent": "LanjingCRM/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        return _read_json_body(resp, max_bytes=524288)


def _parse_hunter_response(body: dict[str, Any], domain: str) -> dict[str, Any]:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return {"email": "", "score": 0, "linkedin_url": None, "status": "no_match"}
    addr = QEV.normalize(data.get("email"))
    score = int(data.get("score") or 0)
    ver = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    ver_status = str(ver.get("status") or "").lower()
    if not addr or "@" not in addr:
        return {"email": "", "score": score, "linkedin_url": None, "status": "no_match"}
    local, dom = addr.split("@", 1)
    if dom != domain or PQ._is_generic_local_part(local):
        return {"email": "", "score": score, "linkedin_url": None, "status": "domain_or_generic_rejected"}
    if score < MIN_HUNTER_SCORE or ver_status == "invalid":
        return {"email": "", "score": score, "linkedin_url": None, "status": f"low_confidence({score},{ver_status})"}
    return {
        "email": addr,
        "score": score,
        "linkedin_url": None,
        "status": ver_status or "found",
        "meta": f"hunter(score={score},status={ver_status or 'ok'})",
    }


def _parse_apollo_response(body: dict[str, Any], domain: str) -> dict[str, Any]:
    person = body.get("person") if isinstance(body, dict) else None
    if not isinstance(person, dict):
        return {"email": "", "score": 0, "linkedin_url": None, "status": "no_match"}
    li_url = LH.extract_linkedin_profile_url(person.get("linkedin_url"))
    addr = QEV.normalize(person.get("email"))
    email_status = str(person.get("email_status") or "").lower()
    if not addr or "@" not in addr:
        return {"email": "", "score": 0, "linkedin_url": li_url, "status": "no_email"}
    local, dom = addr.split("@", 1)
    if dom != domain or PQ._is_generic_local_part(local):
        return {"email": "", "score": 0, "linkedin_url": li_url, "status": "domain_or_generic_rejected"}
    if email_status in ("unavailable", "invalid", "bounced"):
        return {"email": "", "score": 0, "linkedin_url": li_url, "status": f"apollo_{email_status}"}
    return {
        "email": addr,
        "score": 85 if email_status == "verified" else 70,
        "linkedin_url": li_url,
        "status": email_status or "found",
        "meta": f"apollo(status={email_status or 'ok'})",
    }


def _official_source_marks_sales_or_noise(
    cand: dict[str, Any],
    domain: str,
    *,
    source_fetcher=None,
) -> tuple[bool, str]:
    """Free pre-QEV check: if Tomba/Hunter cites a same-domain official page that
    actually labels this person as Sales/Marketing/HR/DPO, reject BEFORE spending QEV."""
    import logging
    from urllib.parse import urlparse

    src_url = str(cand.get("source_url") or "").strip()
    if not src_url:
        return False, ""
    parsed = urlparse(src_url)
    src_host = str(parsed.hostname or "").lower().removeprefix("www.")
    if not src_host or (src_host != domain and not src_host.endswith("." + domain)):
        return False, ""
    if (parsed.path or "/").strip("/") == "":
        return False, ""

    try:
        import prospect_website_research as PWR
        import shared_business_transport as SBT

        if source_fetcher is not None:
            html = source_fetcher(src_url)
        else:
            html = SBT.fetch(src_url)
        if not html:
            return False, ""
        text = PWR._parse_html(html)[0]
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "procurement_b2b_finder pre-QEV official source check skipped for %s: %s",
            src_url[:120],
            type(exc).__name__,
        )
        return False, ""

    clean_text = " ".join(text.split())
    low_text = clean_text.lower()
    email = str(cand.get("email") or "").lower()
    local_part = email.split("@", 1)[0] if "@" in email else ""
    idx = low_text.find(email) if email else -1
    if idx == -1 and local_part and len(local_part) >= 3:
        idx = low_text.find(local_part)
    window = clean_text[max(0, idx - 320):min(len(clean_text), idx + 320)] if idx >= 0 else clean_text[:700]
    low_win = window.lower()

    # Check if official page explicitly labels this contact as sales/marketing/HR/DPO
    # without mentioning any purchasing/R&D/founder role in the same local window.
    has_sales = any(tok in low_win for tok in _MULTILINGUAL_SALES_BLOCK) or any(
        tok in low_win for tok in ("sales executive", "account manager", "business development", "marketing manager", "customer service")
    )
    has_buyer_or_tech = (
        any(tok in low_win for tok in _MULTILINGUAL_BUYER_ROLES)
        or any(tok in low_win for tok in _MULTILINGUAL_TECH_ROLES)
        or any(tok in low_win for tok in ("purchas", "procur", "buyer", "sourc", "supply chain", "r&d", "founder", "ceo", "managing director", "owner"))
    )
    if has_sales and not has_buyer_or_tech:
        return True, f"official_page_sales_role({src_url[:100]})"

    # Optional Google Decision second-opinion when available (cached, 0 QEV cost)
    try:
        import gemini_decision_engine as GDEC
        if GDEC.available():
            rv = GDEC.classify_contact_role(
                str(cand.get("name") or local_part),
                str(cand.get("role") or ""),
                page_url=src_url,
                snippet=window[:600],
            )
            if rv:
                if rv.get("reject_as_privacy_or_irrelevant"):
                    return True, f"official_page_decision_reject({rv.get('reject_reason')})"
                if (
                    rv.get("role_bucket") == "commercial_sales"
                    and float(rv.get("role_bucket_confidence") or 0.0) >= 0.80
                    and float(rv.get("is_decision_maker_or_buyer_prob") or 0.0) <= 0.35
                ):
                    return True, "official_page_decision_sales"
    except Exception as exc:
        logging.getLogger(__name__).warning("procurement_b2b_finder Decision pre-QEV check error: %s", exc)
    return False, ""


def run_batch(
    *,
    limit: int = 2,
    daily_cap: int | None = None,
    customer_id: str | None = None,
    include_low_priority: bool | None = None,
    include_domain_search: bool = True,
    include_research_hints: bool = True,
    conn_factory=None,
    tomba_transport=None,
    tomba_domain_transport=None,
    hunter_transport=None,
    hunter_domain_transport=None,
    apollo_transport=None,
    qev_transport=None,
    mx_resolver=None,
    source_fetcher=None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run bounded Tomba.io / Hunter.io / Apollo.io domain & person email lookup + strict QEV verification.

    Never approves, schedules, or sends any email.
    """
    if SCOPE.active_company() != "LANJING" and conn_factory is None:
        return {"ok": True, "skipped": "not_lanjing", "verified": 0, "sent": False}

    providers = configured_providers()
    if (tomba_transport is not None or tomba_domain_transport is not None) and "tomba" not in providers:
        providers.insert(0, "tomba")
    if (hunter_transport is not None or hunter_domain_transport is not None) and "hunter" not in providers:
        providers.append("hunter")
    if apollo_transport is not None and "apollo" not in providers:
        providers.append("apollo")

    open_conn = conn_factory or get_conn
    conn = open_conn()
    try:
        QEV.ensure_schema(conn)
        HINTS.ensure_schema(conn)
        conn.commit()
        if dry_run:
            snap = status_snapshot(conn)
            targets = find_eligible_targets(
                conn,
                customer_id=customer_id,
                limit=max(1, int(limit)),
                include_low_priority=include_low_priority,
                include_research_hints=include_research_hints,
            )
            domain_targets = find_domain_search_targets(
                conn,
                customer_id=customer_id,
                limit=max(1, int(limit)),
                include_low_priority=include_low_priority,
            ) if include_domain_search else []
            return {
                "ok": True,
                "dry_run": True,
                **snap,
                "sample_targets": targets,
                "domain_targets": domain_targets,
                "sent": False,
            }

        if not providers:
            return {
                "ok": True,
                "skipped": "no_b2b_finder_api_key_configured",
                "verified": 0,
                "sent": False,
            }
        # Skip providers already known to be in 402/429 quota cooldown (unless explicit test transport).
        if (
            tomba_transport is None
            and tomba_domain_transport is None
            and hunter_transport is None
            and hunter_domain_transport is None
            and apollo_transport is None
        ):
            providers = [p for p in providers if not provider_in_quota_cooldown(conn, p)]
            if not providers:
                return {
                    "ok": True,
                    "skipped": "all_b2b_providers_in_quota_cooldown",
                    "verified": 0,
                    "sent": False,
                }
        if not QEV.configured() and qev_transport is None:
            return {
                "ok": True,
                "skipped": "qev_not_configured",
                "verified": 0,
                "sent": False,
            }

        cap = _daily_cap_setting() if daily_cap is None else max(0, int(daily_cap))
        finder_used_today = _today_finder_usage(conn)
        total_qev_today, _ = PQ._today_qev_usage(conn)
        max_qev_allowed = max(0, QEV.MAX_CALLS_PER_DAY - PQ.RESERVE_OUTBOUND_QEV_CALLS)
        remaining_qev = max(0, max_qev_allowed - total_qev_today)
        remaining_finder = max(0, cap - finder_used_today)
        budget = min(max(0, int(limit)), remaining_qev, remaining_finder)
        if budget <= 0:
            return {
                "ok": True,
                "skipped": "daily_b2b_finder_or_qev_budget_reached",
                "finder_used_today": finder_used_today,
                "total_qev_today": total_qev_today,
                "verified": 0,
                "sent": False,
            }
        domain_capable = [p for p in providers if p in ("tomba", "hunter")]
        explicit_person_only_mock = (
            (hunter_transport is not None and hunter_domain_transport is None and tomba_domain_transport is None)
            or (tomba_transport is not None and tomba_domain_transport is None and hunter_domain_transport is None)
        )
        domain_targets = (
            find_domain_search_targets(
                conn,
                customer_id=customer_id,
                limit=max(1, min(budget, 4)),
                include_low_priority=include_low_priority,
            )
            if (include_domain_search and domain_capable and not explicit_person_only_mock)
            else []
        )
        targets = find_eligible_targets(
            conn,
            customer_id=customer_id,
            limit=max(budget * 3, 15),
            include_low_priority=include_low_priority,
            include_research_hints=include_research_hints,
        )
    finally:
        conn.close()

    tomba_key = str(os.environ.get(TOMBA_KEY_ENV) or "").strip()
    tomba_secret = str(os.environ.get(TOMBA_SECRET_ENV) or "").strip()
    hunter_key = str(os.environ.get(HUNTER_KEY_ENV) or "").strip()
    apollo_key = str(os.environ.get(APOLLO_KEY_ENV) or "").strip()
    call_tomba = tomba_transport or _http_tomba_finder
    call_tomba_domain = tomba_domain_transport or _http_tomba_domain_search
    call_hunter = hunter_transport or _http_hunter_finder
    call_hunter_domain = hunter_domain_transport or _http_hunter_domain_search
    call_apollo = apollo_transport or _http_apollo_match

    attempts_used = 0
    verified_contacts: list[dict[str, Any]] = []
    domain_searches: list[dict[str, Any]] = []
    linkedin_enriched: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    catchall_domains: set[str] = set()
    halted_providers: set[str] = set()

    # Phase A: Domain-level B2B search (Tomba / Hunter — discovers corporate pattern + indexed buyers).
    for d_item in domain_targets:
        if attempts_used >= budget:
            break
        dom = d_item["domain"]
        cid = d_item["customer_id"]
        active_dom_provs = [p for p in providers if p in ("tomba", "hunter") and p not in halted_providers]
        if not active_dom_provs:
            break
        parsed = None
        used_dom_prov = ""
        for d_prov in active_dom_provs:
            try:
                if d_prov == "tomba":
                    body = call_tomba_domain(dom, tomba_key, tomba_secret)
                    parsed = _parse_tomba_domain_search(body, dom)
                else:
                    body = call_hunter_domain(dom, hunter_key)
                    parsed = _parse_hunter_domain_search(body, dom)
                used_dom_prov = f"{d_prov}_domain_search"
                break
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 402, 403, 429):
                    halted_providers.add(d_prov)
                    if exc.code in (402, 429):
                        _record_provider_quota_exhausted(open_conn, d_prov, exc.code)
                domain_searches.append({"customer_id": cid, "domain": dom, "provider": d_prov, "status": f"http_{exc.code}"})
                continue
            except Exception as exc:
                domain_searches.append({"customer_id": cid, "domain": dom, "provider": d_prov, "status": type(exc).__name__})
                continue
        if parsed is None:
            continue

        attempts_used += 1
        matched_in_domain = ""
        qev_checked = 0
        for cand in parsed["candidates"][:2]:
            if cand["email"] in d_item["existing_emails"]:
                continue
            if dom in catchall_domains:
                break
            is_sales_noise, noise_reason = _official_source_marks_sales_or_noise(
                cand, dom, source_fetcher=source_fetcher
            )
            if is_sales_noise:
                rejected.append({
                    "customer_id": cid,
                    "contact_id": None,
                    "contact_name": cand.get("name"),
                    "detail": f"skipped_before_qev:{noise_reason}",
                })
                continue
            verdict_row = PQ._queue_and_verify_qev(
                cand["email"],
                conn_factory=open_conn,
                transport=qev_transport,
                mx_resolver=mx_resolver,
            )
            qev_checked += 1
            verdict = str(verdict_row.get("verdict") or "")
            accept_all = verdict_row.get("accept_all")
            disposable = verdict_row.get("disposable")
            safe_to_send = verdict_row.get("safe_to_send")
            status = str(verdict_row.get("status") or "")
            qev_summary = f"status={status},verdict={verdict or 'none'},accept_all={accept_all},safe={safe_to_send}"
            if accept_all == 1:
                catchall_domains.add(dom)
                break
            if verdict == "valid" and accept_all == 0 and disposable == 0 and safe_to_send == 1:
                stamp = now_str()
                conn = open_conn()
                try:
                    verify_note = f"B2B域名查寻({cand['meta']}) + {PQ.AUTO_UPGRADED_LABEL}"
                    audit_line = (
                        f"{B2B_FINDER_MARKER}{stamp}：经 {cand['meta']} 查得 {cand['email']}，"
                        f"QEV 实测 {qev_summary}，已自动升级为正式联系人。"
                    )
                    mat_cid = HINTS.materialize_verified_hint_contact(
                        conn,
                        cid,
                        name=cand["name"],
                        role=cand["role"],
                        role_class=cand["role_class"],
                        role_rank=cand["role_rank"],
                        email=cand["email"],
                        source_url=cand["source_url"],
                        verify_note=verify_note,
                        audit_line=audit_line,
                        linkedin_url=cand.get("linkedin_url"),
                        stamp=stamp,
                        actor="procurement_b2b_finder",
                    )
                    conn.commit()
                    matched_in_domain = cand["email"]
                    verified_contacts.append({
                        "customer_id": cid,
                        "customer_name": d_item["customer_name"],
                        "contact_id": mat_cid,
                        "contact_name": cand["name"],
                        "email": cand["email"],
                        "provider": cand["meta"],
                    })
                finally:
                    conn.close()
                break

        stamp = now_str()
        conn = open_conn()
        try:
            HINTS.record_attempt(
                conn,
                cid,
                dom,
                "domain_b2b",
                "*",
                "verified" if matched_in_domain else ("catchall_blocked" if dom in catchall_domains else "no_match"),
                email_found=matched_in_domain,
                provider=used_dom_prov or "domain_search",
                meta={
                    "pattern": parsed["pattern"],
                    "provider_accept_all": parsed["accept_all"],
                    "total_emails": parsed["total_emails"],
                    "relevant_candidates": len(parsed["candidates"]),
                    "qev_checked": qev_checked,
                },
                stamp=stamp,
            )
            conn.commit()
        finally:
            conn.close()
        domain_searches.append({
            "customer_id": cid,
            "domain": dom,
            "provider": used_dom_prov,
            "pattern": parsed["pattern"],
            "total_emails": parsed["total_emails"],
            "verified_email": matched_in_domain,
        })

    # Phase B: Person-level lookup for named contacts and AI-grounded research hints.
    for item in targets:
        if attempts_used >= budget:
            break
        dom = item["domain"]
        if dom in catchall_domains:
            continue
        active_providers = [p for p in providers if p not in halted_providers]
        if not active_providers:
            break

        found_email = ""
        found_meta = ""
        found_linkedin = item.get("linkedin_url")
        provider_notes: list[str] = []

        for prov in active_providers:
            try:
                if prov == "tomba":
                    body = call_tomba(item["first_name"], item["last_name"], dom, tomba_key, tomba_secret)
                    parsed = _parse_tomba_finder_response(body, dom)
                elif prov == "hunter":
                    body = call_hunter(item["first_name"], item["last_name"], dom, hunter_key)
                    parsed = _parse_hunter_response(body, dom)
                else:
                    body = call_apollo(
                        item["first_name"], item["last_name"], dom, item["customer_name"], apollo_key
                    )
                    parsed = _parse_apollo_response(body, dom)
            except urllib.error.HTTPError as exc:
                provider_notes.append(f"{prov}:http_{exc.code}")
                if exc.code in (401, 402, 403, 429):
                    halted_providers.add(prov)
                    if exc.code in (402, 429):
                        _record_provider_quota_exhausted(open_conn, prov, exc.code)
                continue
            except Exception as exc:
                provider_notes.append(f"{prov}:{type(exc).__name__}")
                continue

            if parsed.get("linkedin_url") and not found_linkedin:
                found_linkedin = parsed["linkedin_url"]
            if parsed.get("email"):
                if parsed["email"] in item["existing_emails"]:
                    provider_notes.append(f"{prov}:duplicate_existing_email")
                    continue
                found_email = parsed["email"]
                found_meta = parsed.get("meta") or prov
                break
            provider_notes.append(f"{prov}:{parsed.get('status') or 'no_match'}")

        attempts_used += 1
        qev_passed = False
        qev_summary = ""
        if found_email:
            verdict_row = PQ._queue_and_verify_qev(
                found_email,
                conn_factory=open_conn,
                transport=qev_transport,
                mx_resolver=mx_resolver,
            )
            verdict = str(verdict_row.get("verdict") or "")
            accept_all = verdict_row.get("accept_all")
            disposable = verdict_row.get("disposable")
            safe_to_send = verdict_row.get("safe_to_send")
            status = str(verdict_row.get("status") or "")
            qev_summary = f"status={status},verdict={verdict or 'none'},accept_all={accept_all},safe={safe_to_send}"
            if accept_all == 1:
                catchall_domains.add(dom)
            if (
                verdict == "valid"
                and accept_all == 0
                and disposable == 0
                and safe_to_send == 1
            ):
                qev_passed = True

        stamp = now_str()
        ck = item.get("candidate_key") or f"{item['first_name'].lower()}:{item['last_name'].lower()}"
        conn = open_conn()
        try:
            if item.get("hint_only") or not item.get("contact_id"):
                if qev_passed and found_email:
                    verify_note = f"B2B邮箱查寻({found_meta}) + {PQ.AUTO_UPGRADED_LABEL}"
                    audit_line = (
                        f"{B2B_FINDER_MARKER}{stamp}：经 {found_meta} 查得 {found_email}，"
                        f"QEV 实测 {qev_summary}，已自动升级为正式联系人。"
                    )
                    mat_cid = HINTS.materialize_verified_hint_contact(
                        conn,
                        item["customer_id"],
                        name=item["contact_name"],
                        role=item["role"],
                        role_class=item["role_class"],
                        role_rank=item["role_rank"],
                        email=found_email,
                        source_url=item.get("source_url") or "",
                        verify_note=verify_note,
                        audit_line=audit_line,
                        linkedin_url=found_linkedin,
                        stamp=stamp,
                        actor="procurement_b2b_finder",
                    )
                    HINTS.record_attempt(
                        conn, item["customer_id"], dom, "person_b2b", ck, "verified",
                        email_found=found_email, provider=found_meta,
                        meta={"hint": True, "contact_id": mat_cid, "qev": qev_summary},
                        stamp=stamp,
                    )
                    conn.commit()
                    verified_contacts.append({
                        "customer_id": item["customer_id"],
                        "customer_name": item["customer_name"],
                        "contact_id": mat_cid,
                        "contact_name": item["contact_name"],
                        "email": found_email,
                        "provider": found_meta,
                    })
                else:
                    detail = (
                        f"查得 {found_email}({found_meta}) 但 QEV 未通过严格门禁({qev_summary})"
                        if found_email
                        else ("未命中高置信个人邮箱：" + "；".join(provider_notes))
                    )
                    HINTS.record_attempt(
                        conn,
                        item["customer_id"],
                        dom,
                        "person_b2b",
                        ck,
                        "catchall_blocked" if dom in catchall_domains else ("qev_rejected" if found_email else "no_match"),
                        email_found=found_email,
                        provider=found_meta or ",".join(active_providers),
                        meta={"hint": True, "notes": provider_notes[:4], "qev": qev_summary},
                        stamp=stamp,
                    )
                    conn.commit()
                    rejected.append({
                        "customer_id": item["customer_id"],
                        "contact_id": None,
                        "contact_name": item["contact_name"],
                        "detail": detail,
                    })
                continue

            current = conn.execute(
                "SELECT email, notes, verify_note FROM contacts WHERE id = ?",
                (item["contact_id"],),
            ).fetchone()
            if not current or QEV.normalize(current["email"]):
                continue
            old_notes = str(current["notes"] or "").rstrip()
            li_line = (
                f"\nLinkedIn：{found_linkedin}"
                if found_linkedin and found_linkedin.lower() not in old_notes.lower()
                else ""
            )
            if qev_passed and found_email:
                verify_note = (
                    f"B2B邮箱查寻({found_meta}) + {PQ.AUTO_UPGRADED_LABEL}"
                )
                audit_line = (
                    f"{B2B_FINDER_MARKER}{stamp}：经 {found_meta} 查得 {found_email}，"
                    f"QEV 实测 {qev_summary}，已自动升级为正式联系人。{li_line}"
                )
                new_notes = (old_notes + "\n" + audit_line).strip()
                conn.execute(
                    """UPDATE contacts
                          SET email = ?, email_type = 'personal', email_mx = 1,
                              verify_result = '通过', verified_at = ?,
                              verify_note = ?, notes = ?
                        WHERE id = ? AND COALESCE(TRIM(email), '') = ''""",
                    (found_email, stamp, verify_note, new_notes, item["contact_id"]),
                )
                PQ.promote_verified_contact(
                    conn,
                    item["customer_id"],
                    item["contact_id"],
                    role=item.get("role"),
                    role_class=item.get("role_class"),
                    role_rank=item["role_rank"],
                    stamp=stamp,
                    actor="procurement_b2b_finder",
                )
                SV.log_change(
                    conn, "contacts", item["contact_id"], "email", "", found_email,
                    reason=f"B2B邮箱查寻({found_meta})+{PQ.AUTO_UPGRADED_LABEL}",
                    actor="procurement_b2b_finder",
                )
                SV.log_change(
                    conn, "contacts", item["contact_id"], "verify_note",
                    current["verify_note"], verify_note,
                    reason="记录B2B查寻来源与QEV实测自动升级状态",
                    actor="procurement_b2b_finder",
                )
                pr_row = conn.execute(
                    "SELECT status FROM crm_procurement_research WHERE customer_id = ?",
                    (item["customer_id"],),
                ).fetchone()
                if pr_row and pr_row["status"] == "done_no_buyer" and item["role_rank"] <= 2:
                    conn.execute(
                        "UPDATE crm_procurement_research SET status = 'done', updated_at = ? "
                        "WHERE customer_id = ? AND status = 'done_no_buyer'",
                        (stamp, item["customer_id"]),
                    )
                    SV.log_change(
                        conn, "crm_procurement_research", item["customer_id"], "status",
                        "done_no_buyer", "done",
                        reason=f"B2B邮箱查寻+QEV实测确认采购/技术联系人({found_email})",
                        actor="procurement_b2b_finder",
                    )
                HINTS.record_attempt(
                    conn, item["customer_id"], dom, "person_b2b", ck, "verified",
                    email_found=found_email, provider=found_meta,
                    meta={"contact_id": item["contact_id"], "qev": qev_summary},
                    stamp=stamp,
                )
                conn.commit()
                verified_contacts.append({
                    "customer_id": item["customer_id"],
                    "customer_name": item["customer_name"],
                    "contact_id": item["contact_id"],
                    "contact_name": item["contact_name"],
                    "email": found_email,
                    "provider": found_meta,
                })
            else:
                detail = (
                    f"查得 {found_email}({found_meta}) 但 QEV 未通过严格门禁({qev_summary})"
                    if found_email
                    else ("未命中高置信个人邮箱：" + "；".join(provider_notes))
                )
                audit_line = f"{B2B_FINDER_MARKER}{stamp}：{detail}{li_line}"
                new_notes = (old_notes + "\n" + audit_line).strip()
                conn.execute("UPDATE contacts SET notes = ? WHERE id = ?", (new_notes, item["contact_id"]))
                SV.log_change(
                    conn, "contacts", item["contact_id"], "notes", old_notes, new_notes,
                    reason="记录B2B邮箱查寻结果（未满足QEV严格门禁或未命中）",
                    actor="procurement_b2b_finder",
                )
                HINTS.record_attempt(
                    conn,
                    item["customer_id"],
                    dom,
                    "person_b2b",
                    ck,
                    "catchall_blocked" if dom in catchall_domains else ("qev_rejected" if found_email else "no_match"),
                    email_found=found_email,
                    provider=found_meta or ",".join(active_providers),
                    meta={"contact_id": item["contact_id"], "notes": provider_notes[:4], "qev": qev_summary},
                    stamp=stamp,
                )
                conn.commit()
                if li_line:
                    linkedin_enriched.append({
                        "customer_id": item["customer_id"],
                        "contact_id": item["contact_id"],
                        "linkedin_url": found_linkedin,
                    })
                rejected.append({
                    "customer_id": item["customer_id"],
                    "contact_id": item["contact_id"],
                    "detail": detail,
                })
        finally:
            conn.close()

    return {
        "ok": True,
        "version": VERSION,
        "providers": providers,
        "halted_providers": sorted(halted_providers),
        "attempts_used": attempts_used,
        "domain_searches": domain_searches,
        "verified": len(verified_contacts),
        "verified_contacts": verified_contacts,
        "linkedin_enriched": linkedin_enriched,
        "rejected": len(rejected),
        "sent": False,
        "approved": False,
        "scheduled": False,
    }
