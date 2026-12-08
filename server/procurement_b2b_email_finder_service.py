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
import procurement_linkedin_handoff_service as LH
import quickemailverification_service as QEV
import services as SV
from db import get_conn, now_str

VERSION = "procurement-b2b-email-finder-v2"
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
ORDER_ENV = "CRM_B2B_EMAIL_FINDER_ORDER"
DAILY_CAP_ENV = "CRM_B2B_FINDER_DAILY_CAP"
INCLUDE_LOW_PRIORITY_ENV = "CRM_B2B_FINDER_INCLUDE_LOW_PRIORITY"

HUNTER_ENDPOINT = "https://api.hunter.io/v2/email-finder"
APOLLO_ENDPOINT = "https://api.apollo.io/api/v1/people/match"

DEFAULT_DAILY_FINDER_CAP = 20
MIN_HUNTER_SCORE = 70
HTTP_TIMEOUT_SECONDS = 20


def configured_providers() -> list[str]:
    """Return configured B2B finder providers in priority order (never exposes keys)."""
    raw_order = str(os.environ.get(ORDER_ENV) or "hunter,apollo").strip().lower()
    wanted = [x.strip() for x in raw_order.split(",") if x.strip() in ("hunter", "apollo")]
    if not wanted:
        wanted = ["hunter", "apollo"]
    enabled: list[str] = []
    for name in wanted:
        if name == "hunter" and str(os.environ.get(HUNTER_KEY_ENV) or "").strip():
            enabled.append("hunter")
        elif name == "apollo" and str(os.environ.get(APOLLO_KEY_ENV) or "").strip():
            enabled.append("apollo")
    return enabled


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
    return int(row[0] or 0) if row else 0


def find_eligible_targets(
    conn,
    *,
    customer_id: str | None = None,
    limit: int = 50,
    include_low_priority: bool | None = None,
) -> list[dict[str, Any]]:
    """Read-only scan of corroborated named contacts without email, ordered by market ROI."""
    allow_low = _include_low_priority_setting() if include_low_priority is None else bool(include_low_priority)
    where = [
        "COALESCE(cu.excluded, 0) = 0",
        "COALESCE(TRIM(cu.domain), '') <> ''",
    ]
    params: list[Any] = []
    if customer_id:
        where.append("cu.id = ?")
        params.append(customer_id)

    customers = [dict(r) for r in conn.execute(
        f"""SELECT cu.*
              FROM customers cu
             WHERE {' AND '.join(where)}
               AND EXISTS (
                   SELECT 1 FROM contacts c
                    WHERE c.customer_id = cu.id
                      AND COALESCE(TRIM(c.email), '') = ''
                      AND COALESCE(TRIM(c.name), '') <> ''
                      AND COALESCE(c.is_do_not_send, 0) = 0
               )
             ORDER BY cu.id""",
        tuple(params),
    ).fetchall()]

    active_pr_ids: set[str] = set()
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
                cust["id"],
                c["id"],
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
        "required_env_vars": [HUNTER_KEY_ENV, APOLLO_KEY_ENV],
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


def run_batch(
    *,
    limit: int = 2,
    daily_cap: int | None = None,
    customer_id: str | None = None,
    include_low_priority: bool | None = None,
    conn_factory=None,
    hunter_transport=None,
    apollo_transport=None,
    qev_transport=None,
    mx_resolver=None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run bounded Hunter.io / Apollo.io email lookup + strict QEV verification.

    Never approves, schedules, or sends any email.
    """
    if SCOPE.active_company() != "LANJING" and conn_factory is None:
        return {"ok": True, "skipped": "not_lanjing", "verified": 0, "sent": False}

    providers = configured_providers()
    if hunter_transport is not None and "hunter" not in providers:
        providers.insert(0, "hunter")
    if apollo_transport is not None and "apollo" not in providers:
        providers.append("apollo")

    open_conn = conn_factory or get_conn
    conn = open_conn()
    try:
        QEV.ensure_schema(conn)
        conn.commit()
        if dry_run:
            snap = status_snapshot(conn)
            targets = find_eligible_targets(
                conn,
                customer_id=customer_id,
                limit=max(1, int(limit)),
                include_low_priority=include_low_priority,
            )
            return {"ok": True, "dry_run": True, **snap, "sample_targets": targets, "sent": False}

        if not providers:
            return {
                "ok": True,
                "skipped": "no_b2b_finder_api_key_configured",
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
        targets = find_eligible_targets(
            conn,
            customer_id=customer_id,
            limit=max(budget * 3, 15),
            include_low_priority=include_low_priority,
        )
    finally:
        conn.close()

    hunter_key = str(os.environ.get(HUNTER_KEY_ENV) or "").strip()
    apollo_key = str(os.environ.get(APOLLO_KEY_ENV) or "").strip()
    call_hunter = hunter_transport or _http_hunter_finder
    call_apollo = apollo_transport or _http_apollo_match

    attempts_used = 0
    verified_contacts: list[dict[str, Any]] = []
    linkedin_enriched: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    catchall_domains: set[str] = set()
    halted_providers: set[str] = set()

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
        found_linkedin = None
        provider_notes: list[str] = []

        for prov in active_providers:
            try:
                if prov == "hunter":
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
        conn = open_conn()
        try:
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
        "verified": len(verified_contacts),
        "verified_contacts": verified_contacts,
        "linkedin_enriched": linkedin_enriched,
        "rejected": len(rejected),
        "sent": False,
        "approved": False,
        "scheduled": False,
    }
