"""Autonomous, research-only lane for newly created Lanjing intake customers.

The intake's technical excluded hold is never released here. The orchestrator
may gather evidence and stage unverified official contacts, but cannot draft,
approve or send messages or change ownership.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import company_runtime_scope as SCOPE
import crm_contact_research_service as CONTACT
import customer_intake as INTAKE
from db import get_conn, now_str
import database_access as DB_ACCESS


class _PgDirectRecoveryRepo:
    """Routes direct PG recovery_query and helper calls to PG-compatible queries."""

    def __init__(self, conn):
        self.conn = conn
        self.recovery_audit = None

    def recovery_query(self, key, args):
        from postgres_intake_recovery_queries import QUERIES

        return self.conn.execute(QUERIES[key], args)

    def domain_history(self, cid):
        return self.conn.execute(
            "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=%s",
            (cid,),
        ).fetchone()

    def card_rows(self, cid, limit):
        return self.conn.execute(
            """SELECT id,email,source,notes FROM contacts WHERE customer_id=%s
               AND trim(COALESCE(email,''))<>'' ORDER BY id COLLATE "C" LIMIT %s""",
            (cid, limit),
        ).fetchall()

    def card_import_audit(self, ct):
        return self.conn.execute(
            """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=%s
               AND field='email' AND actor='web' AND reason LIKE %s LIMIT 1""",
            (ct, "历史展会名片联系人逐条导入%"),
        ).fetchone()


def _recovery_repo(conn, repository):
    if repository is not None:
        if repository.conn is not conn:
            raise ValueError("Intake recovery connection mismatch")
        return repository
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        return _PgDirectRecoveryRepo(conn)
    return None

VERSION = "lanjing-intake-research-v1"
DOMAIN_SEARCH_VERSION = "intake_official_domain_from_company_name_v4_multilingual"
RETRY_MINUTES = (7, 14)
MAX_ATTEMPTS = 3
MAX_BATCH = 5
REPORT_MARKER = "【新客户接入官网研究 · 自动生成】"
# A new, explicitly bounded fetch-size strategy, not an attempt-counter reset.
OVERSIZE_RESEARCH_RECOVERY_VERSION = "larger_official_html_ceiling_v1"
SEMANTIC_EXTRACT_RECOVERY_VERSION = "bounded_stream_semantic_html_v1"
CARD_COUNTRY_HINT_RECOVERY_VERSION = "card_email_country_hint_first_party_v1"
CARD_DIRECT_SITE_RECOVERY_VERSION = "card_email_exact_site_direct_fetch_v1"
CARD_FAKEIP_DOH_RECOVERY_VERSION = "card_email_fakeip_public_doh_v1"
# Discovery hints only, never country proof by themselves. Keep this bounded
# to exact multi-level business mail domains from original exhibition cards.
_CARD_COUNTRY_SUFFIXES = {
    ".com.tr": ("土耳其","Europe/Istanbul"),
    ".com.vn": ("越南","Asia/Ho_Chi_Minh"),
    ".co.kr": ("韩国","Asia/Seoul"),
    ".co.in": ("印度","Asia/Kolkata"),
    ".co.th": ("泰国","Asia/Bangkok"),
    ".com.pk": ("巴基斯坦","Asia/Karachi"),
    ".com.my": ("马来西亚","Asia/Kuala_Lumpur"),
}
_FREE_MAIL_HOSTS = frozenset((
    "gmail.com","googlemail.com","outlook.com","hotmail.com","live.com",
    "yahoo.com","yahoo.co.jp","aol.com","icloud.com","msn.com","qq.com",
    "163.com","126.com","mail.ru","proton.me","protonmail.com",
    "naver.com","daum.net","hanmail.net",
))


def _now():
    return dt.datetime.now(ZoneInfo("Asia/Shanghai"))


def _valid_customer(conn, cid,*,repository=None):
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Intake research connection mismatch")
        return repository.valid_customer(cid)
    row = conn.execute(
        """SELECT * FROM customers c
           WHERE c.id=? AND c.source_primary='Customer Intake'
             AND COALESCE(c.merged_into,'')=''
             AND (
                 (c.excluded=1 AND c.status='待背调'
                  AND c.exclude_reason=?)
                 OR
                 (c.excluded=0 AND c.status='待开发'
                  AND EXISTS(
                      SELECT 1 FROM change_log l
                      WHERE l.entity='crm_intake_trial_jobs'
                        AND l.entity_id=c.id
                        AND l.field='card_independent_website_recovery'))
             )""",(cid,INTAKE.HOLD)
    ).fetchone()
    return dict(row) if row else None


def _original_card_country_hint(conn, customer_id,*,repository=None):
    """A country search HINT, never evidence of incorporation or employment.

    A first-party site must independently identify the exact company before
    any country/time zone is written. Do not use generic provider domains,
    unlinked external-agent enrichments or an importer-created DNC as proof.
    """
    rows=repository.card_rows(customer_id,30) if repository else conn.execute("""SELECT c.id,c.email,c.source,c.notes
         FROM contacts c
         WHERE c.customer_id=? AND trim(COALESCE(c.email,''))<>''
         ORDER BY c.id LIMIT 30""",(customer_id,)).fetchall()
    hints={}
    for row in rows:
        source=str(row["source"] or "")
        imported=source.startswith("Customer Intake business card:")
        if not imported:
            imported=bool(
                "历史展会名片" in str(row["notes"] or "") and
                (repository.card_import_audit(row["id"]) if repository else conn.execute("""SELECT 1 FROM change_log
                    WHERE entity='contacts' AND entity_id=?
                      AND field='email' AND actor='web'
                      AND reason LIKE '历史展会名片联系人逐条导入%'
                    LIMIT 1""",(row["id"],)).fetchone()))
        if not imported:continue
        email=str(row["email"] or "").strip().lower()
        if not re.fullmatch(r"[^\s@,;<>]+@[a-z0-9.-]+",email):
            continue
        host=email.rsplit("@",1)[-1]
        for suffix,(country,zone) in _CARD_COUNTRY_SUFFIXES.items():
            if host.endswith(suffix) and host != suffix.lstrip("."):
                hints[(host,country,zone)]=True
                break
    # Incompatible original-card business domains cannot be resolved by a
    # majority vote; neither may be silently discarded.
    if len(hints)!=1:
        return None
    host,country,zone=next(iter(hints))
    return {"domain":host,"country":country,"tz":zone}


def _original_card_business_domain(conn, customer_id,*,repository=None):
    """Exact original-card business mail host; COUNTRY is intentionally absent.

    Supports .com, .ae, .co.jp etc. Only the source-audited original card
    qualifies, never an agent suggestion or public/free email provider.
    """
    rows=repository.card_rows(customer_id,35) if repository else conn.execute("""SELECT id,email,source,notes FROM contacts
        WHERE customer_id=? AND trim(COALESCE(email,''))<>'' ORDER BY id LIMIT 35""",
        (customer_id,)).fetchall()
    hosts=set()
    for row in rows:
        src=str(row["source"] or "")
        trusted=src.startswith("Customer Intake business card:")
        if not trusted and "历史展会名片" in str(row["notes"] or ""):
            trusted=bool((repository.card_import_audit(row["id"]) if repository else conn.execute("""SELECT 1 FROM change_log
                WHERE entity='contacts' AND entity_id=? AND field='email'
                  AND actor='web' AND reason LIKE '历史展会名片联系人逐条导入%'
                LIMIT 1""",(row["id"],)).fetchone()))
        if not trusted:continue
        addr=str(row["email"] or "").lower().strip()
        if not re.fullmatch(r"[^\s@,;<>]+@[a-z0-9][a-z0-9.-]+",addr):
            continue
        host=addr.rsplit("@",1)[-1]
        if host in _FREE_MAIL_HOSTS or "." not in host or ".." in host:
            continue
        hosts.add(host)
    return next(iter(hosts)) if len(hosts)==1 else None


def enqueue(conn, *, limit=40, due_at=None,repository=None):
    """Idempotent backlog reconciliation (also picks up pre-release customers)."""
    if repository is not None and repository.conn is not conn:raise ValueError("Intake research connection mismatch")
    created = 0
    rows = repository.enqueue_rows(max(1,min(int(limit),200))) if repository else conn.execute(
        """SELECT i.id intake_id,i.customer_id FROM crm_customer_intake i
           JOIN customers c ON c.id=i.customer_id
           WHERE i.status='created_hold' AND c.excluded=1
             AND c.status='待背调' AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(SELECT 1 FROM crm_intake_research_jobs j
                            WHERE j.customer_id=c.id)
           ORDER BY i.created_at,i.id LIMIT ?""",
        (INTAKE.HOLD, max(1,min(int(limit),200)))
    ).fetchall()
    for row in rows:
        now = now_str()
        created += repository.enqueue_row(row,due_at or now,now) if repository else conn.execute(
            DB_ACCESS.sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO crm_intake_research_jobs
                   (id,intake_id,customer_id,status,due_at,created_at,updated_at)
                   VALUES(?,?,?,'pending',?,?,?)""",
                pg="""INSERT INTO crm_intake_research_jobs
                   (id,intake_id,customer_id,status,due_at,created_at,updated_at)
                   VALUES(%s,%s,%s,'pending',%s,%s,%s)
                   ON CONFLICT DO NOTHING""",
            ),
            ("IRJ-"+row["intake_id"],row["intake_id"],row["customer_id"],
             due_at or now,now,now)
        ).rowcount
    return created


def _alternate_official_domain_queries(name: str, country: str) -> list[str]:
    """Distinct search strategy, never a guessed domain or company identity.

    Keep the original legal name for first-party matching. Strip only address
    suffixes from the *search terms* and use local-language discovery hints.
    """
    clean=" ".join(str(name or "").split())
    clean=re.sub(r"(?i)\s+NO\.?\s*\d+\s+(?:ROAD|STREET|ST\.?|LOT)\b.*$",
                 "",clean).strip()
    core=re.sub(r"(?i)\s+(?:CO\.?\s*LTD\.?|COMPANY\s+LIMITED|LTD\.?)$",
                "",clean).strip()
    tokens=[w for w in re.findall(r"[A-Za-z0-9]+",core)
            if w.casefold() not in {"co","ltd","company","limited",
                                    "trading","services","service",
                                    "producing","materials"}]
    brand=" ".join(tokens[:4]) or core
    country_hint="Vietnam" if str(country).strip().casefold() in (
        "vietnam","viet nam","越南") else str(country).strip()
    if country_hint.casefold() in (
            "south korea","korea","republic of korea","韩国","대한민국"):
        # Source discovery, not Hangul legal-name invention. Search explicit
        # local registry and place cues without guessing a Korean entity.
        return [
            f'"{brand}" 대한민국 사업자등록 기업정보',
            f'"{brand}" 한국 회사 공식 홈페이지 연락처',
            f'"{core}" South Korea business registry address',
        ]
    queries=[
        f'"{brand}" "{country_hint}" official website',
        f'"{brand}" "{country_hint}" contact company',
        f'"{core}" trang web chính thức' if country_hint=="Vietnam"
        else f'"{core}" company homepage',
    ]
    return list(dict.fromkeys(queries))[:3]


def _prior_weak_official_candidates(conn, customer_id: str, *, country="", limit=5,repository=None):
    """Retain only official-site candidates from prior worker search audits.

    A result that was weak under the *old* English-only name scorer is neither
    first-party evidence nor a contact. The new resolver must still fetch its
    homepage and match the registered company identity before saving a domain.
    """
    row=repository.domain_history(customer_id) if repository else conn.execute(
        "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=?",
        (customer_id,)
    ).fetchone()
    try:
        payload=json.loads(row["result_json"] or "{}") if row else {}
    except (TypeError,ValueError):
        return []
    import prospect_source_identity_resolver as RESOLVER
    import prospect_public_source_crawler as PSC
    expected_tld=RESOLVER._INTAKE_COUNTRY_CODE.get(
        " ".join(str(country or "").strip().lower().split()),"").lower()
    scored=[]
    seen_hosts=set()
    for attempt in (payload.get("domain_resolution_attempts") or [])[-10:]:
        if not isinstance(attempt,dict):
            continue
        for rejected in (attempt.get("rejected") or [])[:12]:
            if not isinstance(rejected,dict):
                continue
            reason=str(rejected.get("reason") or "")
            if reason not in (
                    "weak_search_identity_match","official_site_unreadable",
                    "website_identity_mismatch"):
                continue
            url=str(rejected.get("url") or "").strip()
            if not url.startswith("https://") or len(url)>360:
                continue
            host=PSC._host(url)
            if (not host or host in seen_hosts or
                    not RESOLVER._candidate_url_ok(url,"","")):
                continue
            cc_match=bool(expected_tld and host.endswith("."+expected_tld))
            # A past homepage mismatch can be a false negative under
            # the old short-country-brand matcher. Limit this rescue to
            # country-code company domains, never random SEO aggregators.
            if reason!="weak_search_identity_match" and not cc_match:
                continue
            if reason=="weak_search_identity_match" and expected_tld and not cc_match:
                continue
            priority={
                "website_identity_mismatch":3,
                "official_site_unreadable":2,
                "weak_search_identity_match":1,
            }[reason]
            scored.append((priority,url))
            seen_hosts.add(host)
    scored.sort(key=lambda x:-x[0])
    return [url for _,url in scored[:max(1,min(int(limit),8))]]


INVALIDATED_COUNTRY_REPORT_MARKER="【作废·跨国同名官网误匹配·历史审计】"


def _blocked_country_conflict_hosts(conn,cid: str,*,repository=None) -> list[str]:
    """Only prior audited auto-rejected domains; never guess blocked hosts."""
    rows=repository.blocked_hosts(cid) if repository else conn.execute(
        """SELECT old_value FROM change_log
           WHERE entity='customers' AND entity_id=? AND field='domain'
             AND actor='lanjing_intake_research_worker'
             AND reason LIKE 'country_identity_conflict_autorepair:%'
           ORDER BY id DESC LIMIT 8""",(cid,)).fetchall()
    return list(dict.fromkeys(
        str(row["old_value"] or "").strip().lower().removeprefix("www.")
        for row in rows if row["old_value"]))


def requeue_wrong_country_official_domains(conn, *, limit=3,repository=None):
    """One-shot correction of *worker-chosen* cross-country same-name sites.

    Read only the saved first-party snippets from the autonomous research
    report, not external/user notes. Only uncontacted soft-held intake
    customers with zero contacts and zero email rows are eligible. Require
    the latest domain provenance to be an autonomous same-name resolver,
    and first-party foreign legal-entity evidence. All original research
    remains in the historical profile (visibly invalidated) and change log.
    No human-supplied site, reply, draft or other customer state is touched.
    """
    repository=_recovery_repo(conn,repository)
    import prospect_source_identity_resolver as RESOLVER
    rows=(repository.recovery_query("requeue_wrong_country_official_domains_0",(INTAKE.HOLD,REPORT_MARKER,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT c.id,c.name,c.country,c.domain,c.profile_md,
                  j.id job_id,j.result_json
           FROM customers c JOIN crm_intake_research_jobs j
             ON j.customer_id=c.id
           JOIN crm_intake_trial_jobs t ON t.customer_id=c.id
           WHERE c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND COALESCE(trim(c.domain),'')<>''
             AND j.status='done'
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence')
                  AS INTEGER)>0
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND instr(COALESCE(c.profile_md,''),?)>0
             AND NOT EXISTS(
                 SELECT 1 FROM contacts x WHERE x.customer_id=c.id)
             AND NOT EXISTS(
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id)
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='country_identity_conflict_autorepair')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,REPORT_MARKER,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        cid,domain=row["id"],str(row["domain"] or "").strip().lower()
        last=(repository.recovery_query("requeue_wrong_country_official_domains_1",(cid,)) if repository else conn.execute(
            """SELECT actor,new_value FROM change_log
               WHERE entity='customers' AND entity_id=?
                 AND field='domain' ORDER BY id DESC LIMIT 1""",
            (cid,))).fetchone()
        if (not last or last["actor"]!="lanjing_intake_research_worker"
                or str(last["new_value"] or "").strip().lower()!=domain):
            continue
        try:
            payload=json.loads(row["result_json"] or "{}")
        except (TypeError,ValueError):
            continue
        findings=payload.get("official_findings") or []
        if not any(
            isinstance(f,dict)
            and str(f.get("site") or "").strip().lower()==domain
            for f in findings):
            continue
        report=str(row["profile_md"] or "").partition(REPORT_MARKER)[2]
        mismatch=RESOLVER.official_country_identity_conflict(
            row["country"],"https://"+domain,report)
        if not mismatch:
            continue
        # Stale first-party snippets can still be useful audit evidence, but
        # must never remain under the active, trusted report marker.
        invalidated=str(row["profile_md"]).replace(
            REPORT_MARKER,INVALIDATED_COUNTRY_REPORT_MARKER,1)
        stamp=now_str()
        updated=(repository.recovery_query("requeue_wrong_country_official_domains_2",(invalidated,stamp,cid,domain,INTAKE.HOLD)) if repository else conn.execute(
            """UPDATE customers SET domain=NULL,profile_md=?,updated_at=?
               WHERE id=? AND domain=? AND excluded=1
                 AND status='待背调' AND source_primary='Customer Intake'
                 AND exclude_reason=? AND COALESCE(merged_into,'')=''""",
            (invalidated,stamp,cid,domain,INTAKE.HOLD)
        )).rowcount
        if not updated:
            continue
        (repository.recovery_query("requeue_wrong_country_official_domains_3",(stamp,stamp,row["job_id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='intake_domain_country_conflict_retry',updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["job_id"])))
        (repository.recovery_query("requeue_wrong_country_official_domains_4",(stamp,stamp,cid)) if repository else conn.execute(
            """UPDATE crm_intake_trial_jobs SET
               stage='auto_deferred_no_domain',
               last_error='company_category_not_established',
               next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND stage='needs_human'
                 AND outbox_id IS NULL""",
            (stamp,stamp,cid)))
        import services as SV
        SV.log_change(
            conn,"customers",cid,"domain",domain,None,
            reason=("country_identity_conflict_autorepair:"
                    +str(mismatch["expected_country"])+" != "
                    +str(mismatch["site_country"])
                    +"; original research retained as invalidated audit; "
                    "company website must be reverified autonomously"),
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        SV.log_change(
            conn,"crm_intake_research_jobs",row["job_id"],
            "country_identity_conflict_autorepair",domain,
            "one_country_consistent_official_site_search",
            reason="原Worker误将跨国英文同名公司认作官网；仅自动纠正尚无联系人/"
                   "邮件且为系统自行识别的软暂挂客户。保留失败记录与次数，"
                   "禁止沿用错误网站，重新核验目标国家企业；不能自动发送。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(cid)
    return recovered


def original_domain_strategy(marker):
    if marker=="intake_korean_card_context_retry":return "korean_card_context"
    if marker in ("intake_domain_alias_retry","intake_domain_periodic_retry",
                  "intake_korean_local_registry_retry","intake_short_name_deep_site_retry",
                  "intake_country_tld_prior_retry"):return "alternate"
    return None


def original_official_options(marker):
    return {"deep_official_channel_recovery":marker=="intake_gateway_sitemap_retry",
            "rendered_official_recovery":marker in ("official_rendered_footer_retry",
                "official_fakeip_doh_retry","official_chromium_coldstart_retry")}


AI_DOMAIN_VERIFY_MIN_CONFIDENCE = 0.8


def _verify_ambiguous_domain_with_ai(customer: dict, domain: str, found: dict,
                                     proof: dict, country: str, *,
                                     verifier=None) -> dict:
    """Fail-closed AI second-opinion check when a candidate domain has no
    brand/acronym match and no business-card email domain corroboration."""
    import email_ai_provider as AIP
    if verifier is None:
        if AIP.quota_wait_state("verify_official_domain_v1"):
            return {"ok": False, "reason": "ai_domain_verification_quota_wait"}
        status = AIP.provider_status()
        if not status.get("configured") or status.get("paused"):
            return {"ok": False, "reason": "ai_domain_verification_unavailable"}
    context = {
        "company_name": str(customer.get("name") or "").strip(),
        "country": str(country or customer.get("country") or "").strip(),
        "card_notes": str(customer.get("notes") or "")[:600],
        "candidate_domain": domain,
        "candidate_url": str(found.get("website") or ("https://" + domain + "/")),
        "search_title": str(proof.get("search_title") or "")[:300],
        "search_description": str(proof.get("search_description") or "")[:500],
        "homepage_excerpt": str(proof.get("homepage_excerpt") or "")[:2400],
        "scraped_emails": list(proof.get("scraped_emails") or [])[:8],
    }
    try:
        verdict = (verifier or AIP.verify_official_domain)(context)
    except Exception as exc:
        return {
            "ok": False,
            "reason": f"ai_domain_verification_error:{type(exc).__name__}",
        }
    if not isinstance(verdict, dict):
        return {"ok": False, "reason": "ai_domain_verification_invalid_response"}
    is_official = verdict.get("is_official_site") is True
    site_type = str(verdict.get("site_type") or "uncertain").strip().lower()
    try:
        confidence = float(verdict.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    reason_text = str(verdict.get("reason") or "").strip()[:240]
    if is_official and site_type == "official_company" and confidence >= AI_DOMAIN_VERIFY_MIN_CONFIDENCE:
        return {
            "ok": True,
            "site_type": site_type,
            "confidence": round(confidence, 3),
            "reason": reason_text,
        }
    return {
        "ok": False,
        "reason": f"ai_domain_verification_rejected:{site_type}",
        "site_type": site_type,
        "confidence": round(confidence, 3),
        "ai_reason": reason_text,
    }


def resolve_missing_domain(conn, customer: dict, *, resolver=None,
                           strategy: str | None = None, repository=None,
                           domain_verifier=None) -> dict:
    """Owner-neutral, strong first-party verification for name-only intakes.

    Search results are candidate URLs, not evidence. The website content must
    independently match the exact submitted company identity. Do not guess
    company-name domains, automatically merge customers or enable sending.
    """
    if repository is not None and (repository.conn is not conn or resolver is None):raise ValueError("Explicit isolated identity resolver required")
    if customer.get("domain"):
        return {"ok":True,"domain":customer["domain"],"changed":False}
    name=str(customer.get("name") or "").strip()
    country=str(customer.get("country") or "").strip()
    card_domain=_original_card_business_domain(conn,customer["id"],repository=repository)
    card_hint=(_original_card_country_hint(conn,customer["id"],repository=repository)
               if not country else None)
    if card_hint and card_hint["domain"]!=card_domain:
        card_hint=None  # conflicting original sources; no ccTLD vote
    if len(name)<5:
        return {"ok":False,"reason":"company_name_insufficient",
                "diagnostics":{"stage":"input_preflight","search_calls":0,
                               "company_name_present":bool(name),
                               "country_present":bool(country)}}
    # Do not require a country before researching a company's country.
    # Old country_missing exited with ZERO searches and could never recover
    # e.g. .com, .ae, .co.jp or an original card with no business mail host.
    country=country or (card_hint["country"] if card_hint else "")
    intake_row=repository.identity_evidence(customer["id"],linked=True) if repository else conn.execute(
        """SELECT i.evidence_json FROM crm_intake_research_jobs j
           JOIN crm_customer_intake i ON i.id=j.intake_id
           WHERE j.customer_id=? AND i.status='created_hold'
           LIMIT 1""",
        (customer["id"],),
    ).fetchone()
    if not intake_row:
        intake_row=repository.identity_evidence(customer["id"],linked=False) if repository else conn.execute(
            """SELECT evidence_json FROM crm_customer_intake
               WHERE customer_id=? AND status='created_hold'
               ORDER BY created_at,id LIMIT 1""",
            (customer["id"],),
        ).fetchone()
    try:
        evidence_urls=json.loads(intake_row["evidence_json"] or "[]") if intake_row else []
    except (TypeError,ValueError):
        evidence_urls=[]
    if not isinstance(evidence_urls,list):
        evidence_urls=[]
    evidence_urls=[str(x).strip() for x in evidence_urls
                   if isinstance(x,str) and str(x).strip()][:15]
    # New enrichment rows are independent leads; the original created_hold
    # snapshot is not automatically updated when an Agent adds a source.
    # Bring these links into *candidate discovery only*. Resolver must still
    # fetch first-party pages and match the exact legal company identity.
    incoming=repository.identity_incoming(customer["id"]) if repository else conn.execute(
        """SELECT evidence_json FROM crm_customer_intake
           WHERE customer_id=? AND source='external_agent_enrichment'
             AND status IN ('research_appended','contact_added')
           ORDER BY created_at DESC,id DESC LIMIT 12""",
        (customer["id"],)
    ).fetchall()
    newer_urls=[]
    for item in incoming:
        try:
            urls=json.loads(item["evidence_json"] or "[]")
        except (TypeError,ValueError):
            continue
        if not isinstance(urls,list):
            continue
        for candidate in urls[:10]:
            if (isinstance(candidate,str)
                    and candidate.startswith(("https://","http://"))
                    and candidate not in newer_urls):
                newer_urls.append(candidate)
    evidence_urls=list(dict.fromkeys(newer_urls[:10]+evidence_urls))[:15]
    import prospect_source_identity_resolver as RESOLVER
    resolve=resolver or RESOLVER.resolve_official_site
    identity={"company_name":name,"source_url":"","profile_url":"",
              "evidence_urls":evidence_urls,
              "card_email_domain_candidate_url":(
                  "https://"+card_domain+"/" if card_domain else ""),
              "prior_weak_search_candidate_urls":_prior_weak_official_candidates(
                  conn,customer["id"],country=country,repository=repository),
              "blocked_country_conflict_hosts":_blocked_country_conflict_hosts(
                  conn,customer["id"],repository=repository)}
    if card_domain and (resolver is None or repository is not None):
        suffix=card_domain
        result=resolve(identity,country=country,search_queries=[
            f'"{name}" "{suffix}"',
            f'"{name}" "{country}" official website' if country else
                f'"{name}" official business address',
            f'site:{suffix} "{name}"',
        ],site_check_cap=3)
    elif strategy=="korean_card_context" and (resolver is None or repository is not None):
        result=resolve(
            identity,country=country,
            search_queries=_korean_card_context_queries(conn,customer["id"],name,repository=repository),
            site_check_cap=3)
    elif strategy=="alternate" and (resolver is None or repository is not None):
        result=resolve(
            identity,country=country,
            search_queries=_alternate_official_domain_queries(name,country),
            site_check_cap=3)
    else:
        result=resolve(identity,country=country)
    found=result.get("resolution") or {}
    proof=found.get("evidence") or {}
    domain=str(found.get("domain") or "").lower().strip()
    import third_party_directory_policy as DIR_POLICY
    if (result.get("status")!="verified" or found.get("confidence")!="high"
            or not proof.get("homepage_match")
            or int(proof.get("website_pages_checked") or 0)<1
            or not domain or domain in ("localhost","127.0.0.1")
            or domain.endswith((".local",".invalid",".example",".test"))
            or DIR_POLICY.is_directory_or_platform_host(domain)):
        return {"ok":False,"reason":"official_company_domain_unverified",
                "resolver_status":result.get("status"),
                "diagnostics":result.get("diagnostics") or {}}
    if card_domain and domain.removeprefix("www.")!=card_domain:
        return {"ok":False,"reason":"card_country_hint_official_identity_mismatch",
                "resolver_status":result.get("status"),
                "candidate_domain":domain,
                "diagnostics":result.get("diagnostics") or {}}
    # Only an actual public business address on the name-matched first-party
    # website is strong enough to provide operational country/time zone.
    # Domain suffix and MX remain discovery hints only.
    geo=proof.get("office_geo") or {}
    geo_source=urlsplit(str(geo.get("source_url") or "")) if isinstance(geo,dict) else None
    verified_geo=(geo if isinstance(geo,dict)
                  and geo.get("evidence_kind")=="verified_first_party_office_address"
                  and geo_source.scheme=="https"
                  and (geo_source.hostname or "").lower().removeprefix("www.")==domain
                  else {})
    geo_country=str(verified_geo.get("country") or "")
    geo_tz=str(verified_geo.get("tz") or "")
    if card_hint and geo_country and geo_country!=card_hint["country"]:
        return {"ok":False,"reason":"card_country_hint_official_identity_mismatch",
                "diagnostics":result.get("diagnostics") or {}}
    was_country_missing=not str(customer.get("country") or "").strip()
    was_tz_missing=not str(customer.get("tz") or "").strip()
    if was_country_missing and not geo_country:
        return {"ok":False,"reason":"first_party_office_geo_unverified",
                "resolver_status":"website_verified_geo_unverified",
                "diagnostics":result.get("diagnostics") or {}}
    if was_country_missing and not card_domain and not evidence_urls:
        # A matching company name on a search page is NOT enough to bind
        # the site to the original card when another same-name business
        # might exist abroad. Need card-company domain or independently
        # submitted company-specific first-party evidence.
        return {"ok":False,"reason":"company_first_party_site_not_linked_to_card",
                "diagnostics":result.get("diagnostics") or {}}
    from importers import common as COUNTRY
    existing_country=COUNTRY.normalize_country(
        str(customer.get("country") or "").strip())
    if existing_country and geo_country and geo_country!=existing_country:
        # Branch contact address differs from HQ/owner confirmed country:
        # do not silently overwrite customer or incorrectly assign time zone.
        verified_geo={}
        geo_country=geo_tz=""
    collision=repository.domain_collision(customer["id"],domain) if repository else conn.execute(
        """SELECT id FROM customers WHERE id<>?
           AND lower(trim(COALESCE(domain,'')))=?
           AND COALESCE(merged_into,'')='' LIMIT 1""",
        (customer["id"],domain)).fetchone()
    if collision:
        return {"ok":False,"reason":"official_domain_conflicts_with_existing_customer",
                "diagnostics":result.get("diagnostics") or {},
                "candidate_domain":domain}
    domain_brand_matched=(
        bool(proof["domain_match"])
        if "domain_match" in proof
        else bool(RESOLVER._domain_brand_evidence(name,domain))
    )
    ai_domain_note=""
    if not card_domain and not domain_brand_matched:
        import email_ai_provider as AIP
        # In production (resolver is None) or whenever a verifier/provider is
        # present, ALWAYS run the fail-closed AI second-opinion check before
        # persisting a non-brand-matching domain. Only skip in synthetic unit
        # tests that inject a fake resolver with no AI configured.
        if domain_verifier is not None or resolver is None or AIP.provider_status().get("configured"):
            ai_check=_verify_ambiguous_domain_with_ai(
                customer,domain,found,proof,country,verifier=domain_verifier)
            if not ai_check.get("ok"):
                return {"ok":False,"reason":ai_check.get("reason") or "ai_domain_verification_rejected",
                        "resolver_status":result.get("status"),
                        "candidate_domain":domain,
                        "ai_domain_check":ai_check,
                        "diagnostics":result.get("diagnostics") or {}}
            ai_domain_note=(
                f"; ai_domain_verified(conf={ai_check.get('confidence')}, "
                f"reason={ai_check.get('reason') or 'official_company'})"
            )
    geo_marker=geo_country or None
    updated=repository.save_domain(customer,domain,geo_country,geo_tz,now_str()) if repository else conn.execute(
        """UPDATE customers SET domain=?,
                  country=CASE WHEN CAST(? AS TEXT) IS NOT NULL
                      AND trim(COALESCE(country,''))='' THEN ? ELSE country END,
                  tz=CASE WHEN CAST(? AS TEXT) IS NOT NULL
                      AND trim(COALESCE(tz,''))='' THEN ? ELSE tz END,
                  updated_at=?
           WHERE id=? AND (domain IS NULL OR trim(domain)='')
             AND source_primary='Customer Intake'
             AND COALESCE(merged_into,'')=''
             AND trim(COALESCE(country,''))=?
             AND trim(COALESCE(tz,''))=?
             AND (
                 (excluded=1 AND status='待背调'
                  AND exclude_reason=?)
                 OR
                 (excluded=0 AND status='待开发'
                  AND EXISTS(
                     SELECT 1 FROM change_log l
                     WHERE l.entity='crm_intake_trial_jobs'
                       AND l.entity_id=customers.id
                       AND l.field='card_independent_website_recovery'))
             )""",
        (domain,geo_marker,geo_country or None,
         geo_tz or None,geo_tz or None,
         now_str(),customer["id"],
         str(customer.get("country") or "").strip(),
         str(customer.get("tz") or "").strip(),INTAKE.HOLD)).rowcount
    if not updated:
        return {"ok":False,"reason":"intake_identity_changed_during_domain_research"}
    import services as SV
    SV.log_change(
        conn,"customers",customer["id"],"domain",None,domain,
        reason=(DOMAIN_SEARCH_VERSION+
                "; matching company name in first-party website HTML"+
                ai_domain_note+
                "; not buyer demand or a verified mailbox"),
        actor="lanjing_intake_research_worker",write_row=repository.audit_row if repository else None)
    if geo_country and was_country_missing:
        SV.log_change(
            conn,"customers",customer["id"],"country",None,geo_country,
            reason=("first_party_office_geo_v1; "+str(verified_geo.get("source_url"))+
                    "; source excerpt: "+str(verified_geo.get("excerpt") or "")[:180]+
                    "; operational office location, not legal incorporation"),
            actor="lanjing_intake_research_worker",write_row=repository.audit_row if repository else None)
    if geo_tz and was_tz_missing:
        SV.log_change(
            conn,"customers",customer["id"],"tz",None,geo_tz,
            reason=("first_party_office_geo_v1; verified office "+geo_country+
                    "; "+str(verified_geo.get("source_url"))+
                    "; for multi-zone nations requires explicit local state/city"),
            actor="lanjing_intake_research_worker",write_row=repository.audit_row if repository else None)
    return {"ok":True,"domain":domain,"changed":True,
            "card_country_hint_verified":bool(card_hint and geo_country),
            "country_verified":bool(geo_country),
            "timezone_verified":bool(geo_tz),
            "resolver_status":result.get("status"),
            "diagnostics":result.get("diagnostics") or {}}


def requeue_korean_local_registry_strategy(conn, *, limit=3,repository=None):
    """One immediate Korean-local strategy after generic official lookup failed.

    A source-preserved named card can proceed independently through the
    first-touch lane, but official registration/site search still matters.
    This retries using distinct Korean business/registry terms only once,
    with existing attempts retained, without fabricating a Hangul legal name.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_korean_local_registry_strategy_0",(INTAKE.HOLD,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_customer_intake i ON i.customer_id=c.id
             AND i.status='created_hold'
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')=''
             AND c.source_primary='Customer Intake'
             AND COALESCE(c.merged_into,'')=''
             AND ( (c.excluded=1 AND c.status='待背调'
                    AND c.exclude_reason=?)
                OR (c.excluded=0 AND c.status='待开发'
                    AND EXISTS(
                        SELECT 1 FROM change_log l
                        WHERE l.entity='crm_intake_trial_jobs'
                          AND l.entity_id=c.id
                          AND l.field='card_independent_website_recovery')))
             AND (i.notes LIKE '%名片%' OR i.notes LIKE '%business card%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='korean_local_registry_query_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_korean_local_registry_strategy_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='intake_korean_local_registry_retry',
                   updated_at=?
               WHERE id=? AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"]))).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "korean_local_registry_query_recovery",
                "generic_same_name_search_failed",
                "bounded_korean_local_company_registry_query_now",
                reason="切换韩国本地企业登记/韩文公司检索关键词；"
                       "不等待原24小时官网复查。名片个人联系人另行"
                       "独立核验；不绕过国家身份、禁联、人工审批。",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def _korean_card_context_queries(conn, customer_id: str, name: str,*,repository=None) -> list[str]:
    """Original card data is search context, never identity or buyer proof."""
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("_korean_card_context_queries_0",(customer_id,)) if repository else conn.execute(
        """SELECT notes FROM crm_customer_intake
           WHERE customer_id=? AND status='created_hold'
           ORDER BY created_at,id LIMIT 4""",(customer_id,)
    )).fetchall()
    name=" ".join(str(name or "").replace('"'," ").split())[:90]
    for row in rows:
        memo=str(row["notes"] or "")[:24000]
        if not re.search(r"名片|business\s*card",memo,re.I):
            continue
        person=re.search(
            r"候选联系人：[^\n]{0,220}?姓名[：:]\s*([^；;\n]{3,80})",memo)
        if not person:
            continue
        person=" ".join(person.group(1).split("/")[0].replace('"'," ").split())
        if not re.fullmatch(r"[A-Za-z. -]{4,65}",person):
            continue
        core=re.sub(r"(?i)\s+(?:corp(?:oration)?\.?|co\.?\s*ltd\.?|limited)$",
                    "",name).strip()
        sector=("masterbatch" if re.search(r"masterbatch|母粒",memo,re.I)
                else "polymer")
        return [f'"{name}" "{person}" Korea company',
                f'"{core}" {sector} Korea']
    return []


def requeue_korean_card_context_once(conn, *, limit=3,repository=None):
    """One different autonomous search after the Korean registry probe fails."""
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_korean_card_context_once_0",(INTAKE.HOLD,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,c.name FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')=''
             AND c.source_primary='Customer Intake'
             AND c.excluded=1 AND c.status='待背调'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND EXISTS(SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='korean_local_registry_query_recovery')
             AND NOT EXISTS(SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='korean_card_context_query_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        if not _korean_card_context_queries(conn,row["customer_id"],row["name"],repository=repository):
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_korean_card_context_once_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='intake_korean_card_context_retry',updated_at=?
               WHERE id=? AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"]))).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "korean_card_context_query_recovery",
                "korean_registry_queries_exhausted",
                "one_source_preserved_card_context_search",
                reason="名片姓名与行业只作为差异化官网搜索词，不推定"
                       "公司身份、采购、邮箱有效，不重置尝试次数或解除禁联",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_alternate_domain_search(conn, *, limit=5,repository=None):
    """One fresh, bounded Vietnamese-name search after exact queries failed.

    An official domain still needs actual first-party legal-identity proof;
    external customs directories cannot become a company homepage.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_alternate_domain_search_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),12)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=?
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='domain_alias_search_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),12)))
    )).fetchall()
    out=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_alternate_domain_search_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='intake_domain_alias_retry',updated_at=?
               WHERE id=? AND status='needs_human'
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "domain_alias_search_recovery",
                "same_exact_queries_failed_three_times",
                "different_local_language_queries_once",
                reason="用不同的本地化公司简称/越南语官网关键词补查一轮，"
                       "增加独立候选官网核验；不接收海关平台充当官网，"
                       "不重置背调次数或解除发信门禁",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            out.append(row["customer_id"])
    return out


def requeue_localized_weak_domain_candidate(conn, *, limit=4,repository=None):
    """Retry once when a formerly discarded search result merits first-party proof.

    Previous search rejected accented/local-language or abbreviated candidate
    sites BEFORE fetching their homepage. The resolver now folds Latin accents,
    checks 3+ token brand initials, and can identify an actual company from its
    fetched site. Only preexisting, audited weak-search candidates qualify.
    Never copy a submitted URL or contact into customer records, grant sending,
    reset attempts, or loop after this bounded strategy is tried.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_localized_weak_domain_candidate_0",(INTAKE.HOLD,max(1,min(int(limit),10)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status IN ('auto_deferred','needs_human','evidence_exhausted')
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND json_valid(j.result_json)
             AND EXISTS(
                 SELECT 1 FROM json_each(
                     j.result_json,'$.domain_resolution_attempts') a,
                     json_each(a.value,'$.rejected') r
                 WHERE json_extract(r.value,'$.reason')='weak_search_identity_match'
                   AND json_extract(r.value,'$.url') LIKE 'https://%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                   AND l.field='localized_weak_candidate_identity_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),10)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        updated=(repository.recovery_query("requeue_localized_weak_domain_candidate_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,last_error='intake_localized_name_retry',
               updated_at=?
               WHERE id=? AND status IN
                   ('auto_deferred','needs_human','evidence_exhausted')
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not updated:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "localized_weak_candidate_identity_recovery",
            "search_result_rejected_without_homepage_identity_check",
            "one_multilingual_first_party_identity_recheck",
            reason="旧搜索将公司越南语等带音调名称/品牌首字母网址"
                   "提前判为弱匹配，未访问官网；新策略优先检索"
                   "并核验官网正文，不依赖客户人工补填官网。"
                   "只复核一次，保留旧研究次数和所有发信门禁。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_short_company_name_site_path_recovery(conn, *, limit=3,repository=None):
    """One bounded retry for old short country-brand legal-name false negatives.

    Only prior autonomous search with recorded unreadable/weak candidate
    URLs qualifies. A third-party hit remains a lead, not official proof.
    No resets, drafted mail, sender permissions or manual overrides.
    """
    repository=_recovery_repo(conn,repository)
    import prospect_source_identity_resolver as RESOLVER
    rows=(repository.recovery_query("requeue_short_company_name_site_path_recovery_0",(INTAKE.HOLD,max(1,min(int(limit),12)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,c.name
           FROM crm_intake_research_jobs j JOIN customers c
             ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND json_valid(j.result_json)
             AND EXISTS(
                 SELECT 1 FROM json_each(
                     j.result_json,'$.domain_resolution_attempts') a,
                     json_each(a.value,'$.rejected') r
                 WHERE json_extract(r.value,'$.reason') IN
                       ('official_site_unreadable','weak_search_identity_match')
                   AND json_extract(r.value,'$.url') LIKE 'https://%')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='short_name_deep_page_probe_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),12)))
    )).fetchall()
    recovered=[]
    for row in rows:
        name=str(row["name"] or "")
        tokens=RESOLVER._ascii_tokens(name)
        words=re.findall(r"[a-z0-9]+",name.lower())
        if not (len(tokens)==1 and len(tokens[0])>=3
                and any(w in RESOLVER._COUNTRY_TOKENS for w in words)):
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_short_company_name_site_path_recovery_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='intake_short_name_deep_site_retry',updated_at=?
               WHERE id=? AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"]))).rowcount
        if not changed:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "short_name_deep_page_probe_recovery",
            "short_country_brand_domain_rejected_under_old_name_gate",
            "one_new_first_party_short_name_and_deep_page_probe",
            reason="短公司名国家+品牌组合与同域介绍页补查；旧官网不可读不等于"
                   "企业不存在。仅自动补查一次并保留原搜索次数和全部发件门禁；"
                   "第三方目录只能作为待交叉核验线索",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_country_tld_prior_candidate_once(conn,*,limit=2,repository=None):
    """Repair one previously skipped country-code candidate under old ranking.

    Runs only after the prior short-name recovery was *tried* and still
    yielded no verified domain, and only when an old same-country site URL
    was never checked by the latest attempt. This is not indefinite retry:
    one audit marker per job, unchanged attempts, no contact/outreach effect.
    """
    repository=_recovery_repo(conn,repository)
    import prospect_public_source_crawler as PSC
    import prospect_source_identity_resolver as RESOLVER
    rows=(repository.recovery_query("requeue_country_tld_prior_candidate_once_0",(INTAKE.HOLD,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,j.result_json,c.country
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND json_valid(j.result_json)
             AND EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='short_name_deep_page_probe_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='country_tld_prior_candidate_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        try:
            data=json.loads(row["result_json"] or "{}")
            attempts=data.get("domain_resolution_attempts") or []
            latest=attempts[-1] if attempts else {}
        except (ValueError,TypeError,IndexError):
            continue
        checked={
            PSC._host(x.get("url"))
            for x in (latest.get("candidate_checks") or [])
            if isinstance(x,dict) and x.get("url")
        }
        tld=RESOLVER._INTAKE_COUNTRY_CODE.get(
            " ".join(str(row["country"] or "").strip().lower().split()),"").lower()
        if not tld:
            continue
        prior=_prior_weak_official_candidates(
            conn,row["customer_id"],country=row["country"],repository=repository)
        newly_eligible=[
            url for url in prior
            if PSC._host(url).endswith("."+tld)
            and PSC._host(url) not in checked
        ]
        if not newly_eligible:
            continue
        stamp=now_str()
        updated=(repository.recovery_query("requeue_country_tld_prior_candidate_once_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='intake_country_tld_prior_retry',updated_at=?
               WHERE id=? AND status='auto_deferred'
                 AND last_error='official_company_domain_unverified'""",
            (stamp,stamp,row["id"]))).rowcount
        if not updated:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "country_tld_prior_candidate_recovery",
            "old_country_code_domain_candidate_missed_by_search_budget",
            "one_prioritized_first_party_candidate_check",
            reason="同国家域名曾进入旧研究但未被新版首页检查；修复域名优先级后"
                   "仅重试一次并保留所有研究次数。第三方来源不作官网证明，"
                   "无真实官网原文不解除人工审批或发件门禁。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_false_korean_trade_day_type_once(conn, *, limit=2,repository=None):
    """Reclassify a formerly trader-tagged Korean factory from official HTML.

    The old generic token "무역" matched "무역의 날" (Trade Day) news and
    incorrectly outranked actual product manufacturing. Require the saved
    WORKER first-party report to show production + multiple feedstock grades,
    an independently verified customer domain, a done research job with the
    old trader label, and no outbox. No manual company edit or email release.
    """
    repository=_recovery_repo(conn,repository)
    import lanjing_intake_progress_service as PROGRESS
    rows=(repository.recovery_query("requeue_false_korean_trade_day_type_once_0",(INTAKE.HOLD,max(1,min(int(limit),6)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,c.domain,c.profile_md
           FROM crm_intake_research_jobs j JOIN customers c
             ON c.id=j.customer_id
           WHERE j.status='done' AND json_valid(j.result_json)
             AND json_extract(
                 j.result_json,'$.official_findings[0].company_type')='trader'
             AND c.country IN ('韩国','South Korea','Korea',
                               'Republic of Korea','대한민국')
             AND COALESCE(trim(c.domain),'')<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM email_outbox m WHERE m.customer_id=c.id)
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='korean_trade_day_type_false_positive_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),6)))
    )).fetchall()
    out=[]
    for row in rows:
        evidence=PROGRESS.first_party_report_category(
            row["profile_md"],row["domain"],row["id"])
        if not str(evidence).startswith("官网列示基础化工产品生产链："):
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_false_korean_trade_day_type_once_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='korean_trade_day_type_reclassification',
               updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"]))).rowcount
        if not changed:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "korean_trade_day_type_false_positive_recovery",
            "trade_day_news_misclassified_as_trading_company",
            "one_updated_korean_manufacturer_site_classification",
            reason="旧类型引擎把韩国贸易之日新闻误认定为化工贸易商；"
                   "仅以已采集本公司官网的生产线/多个基础化工产品为恢复依据。"
                   "研究次数原样保留，仅自动重新读取行业类型，不转化为"
                   "添加剂采购需求，也不自动生成或发送邮件。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        out.append(row["customer_id"])
    return out


def requeue_periodic_domain_refresh(conn, *, current=None, limit=2,repository=None):
    """Evidence-free leads get at most two short, strategy-bounded recrawls."""
    repository=_recovery_repo(conn,repository)
    current=current or _now()
    stamp=current.strftime("%Y-%m-%d %H:%M:%S")
    rows=(repository.recovery_query("requeue_periodic_domain_refresh_0",(stamp,stamp,INTAKE.HOLD,max(1,min(limit,5)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,j.due_at FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='auto_deferred'
             AND j.last_error='official_company_domain_unverified'
             AND (j.due_at<=?
                  OR (j.due_at>datetime(?,'+2 days')
                      AND NOT EXISTS(
                         SELECT 1 FROM change_log l
                         WHERE l.entity='crm_intake_research_jobs'
                           AND l.entity_id=j.id
                           AND l.field='legacy_domain_cooldown_recovery')))
             AND (SELECT COUNT(*) FROM change_log l
                    WHERE l.entity='crm_intake_research_jobs'
                      AND l.entity_id=j.id
                      AND l.field='periodic_official_domain_refresh')<2
             AND COALESCE(trim(c.domain),'')=''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
           ORDER BY j.due_at,j.id LIMIT ?""",
        (stamp,stamp,INTAKE.HOLD,max(1,min(limit,5)))
    )).fetchall()
    out=[]
    for row in rows:
        updated=(repository.recovery_query("requeue_periodic_domain_refresh_1",(stamp,now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=?,last_error='intake_domain_periodic_retry',
               updated_at=? WHERE id=? AND status='auto_deferred'""",
            (stamp,now_str(),row["id"])
        )).rowcount
        if updated:
            import services as SV
            if row["due_at"]>(
                    current+dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"):
                SV.log_change(
                    conn,"crm_intake_research_jobs",row["id"],
                    "legacy_domain_cooldown_recovery",
                    "old_14_day_delay","immediate_bounded_refresh",
                    reason="旧14天静默暂缓不再阻断短期复核；仍严格验证官网",
                    actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "periodic_official_domain_refresh",
                "no_independently_verified_official_site",
                "new_bounded_local_language_search",
                reason="无官网客户按24h短周期限额复核；新增来源立即唤醒，旧研究次数保留，"
                       "仅第一方公司身份匹配后可进入邮件准备",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            out.append(row["customer_id"])
    return out


def requeue_late_enrichment_evidence(conn, *, limit=8,repository=None):
    """Fresh external evidence immediately defeats a passive research cooldown.

    Source additions are *hints* to verify, never first-party approval. Rely
    on the last completed research update time as the event high-watermark;
    this means the same event cannot keep triggering paid research on every
    scheduler pass. Only the exact intake technical hold is eligible.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_late_enrichment_evidence_0",(INTAKE.HOLD,max(1,min(limit,25)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,j.status,c.domain
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           LEFT JOIN crm_intake_trial_jobs t ON t.customer_id=c.id
           WHERE j.status IN ('done','auto_deferred','needs_human','evidence_exhausted')
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND (
                  (j.status IN ('auto_deferred','evidence_exhausted')
                   AND j.last_error='official_company_domain_unverified')
                  OR (j.status='needs_human'
                      AND j.last_error='official_company_domain_unverified')
                  OR (j.status='done' AND t.outbox_id IS NULL
                      AND t.last_error='official_contact_missing_or_suppressed')
             )
             AND (
                 EXISTS(
                    SELECT 1 FROM crm_customer_intake i
                    WHERE i.customer_id=j.customer_id
                      AND i.source='external_agent_enrichment'
                      AND i.status IN ('research_appended','contact_added')
                      AND i.created_at>j.updated_at
                      AND json_valid(i.evidence_json)
                      AND json_array_length(i.evidence_json)>0)
                 OR EXISTS(
                    SELECT 1 FROM crm_customer_intake i
                    JOIN change_log l
                      ON l.entity='crm_customer_intake'
                     AND l.entity_id=i.id
                     AND l.field='evidence_urls'
                    WHERE i.customer_id=j.customer_id
                      AND i.status='created_hold'
                      AND l.changed_at>j.updated_at)
             )
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(limit,25)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_late_enrichment_evidence_1",(stamp,stamp,row["id"],row["status"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='fresh_external_source_evidence',
                   updated_at=? WHERE id=? AND status=?""",
            (stamp,stamp,row["id"],row["status"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "fresh_intake_evidence_recovery",
                row["status"],"new_evidence_research_due",
                reason="新增独立来源或官网联系页面线索触发即时取证，"
                       "不受静态14/30天等待期限制；仅重新核验，"
                       "不可凭外部Agent线索自动解禁或发送",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_corrected_intake_inputs(conn, *, limit=8,repository=None):
    """Allow one additional attempt only after auditable new intake evidence.

    Source evidence is a separate recovery lane from company-name/country
    correction. Both preserve attempts, customer holds and human approval.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_corrected_intake_inputs_0",(INTAKE.HOLD,max(1,min(int(limit),30)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,j.last_error,
                  CASE WHEN j.last_error='official_company_domain_unverified'
                    AND EXISTS(SELECT 1 FROM change_log l
                               WHERE l.entity='crm_customer_intake'
                                 AND l.entity_id=i.id AND l.field='evidence_urls'
                                 AND l.changed_at>=COALESCE(
                                   (SELECT MAX(started.changed_at) FROM change_log started
                                    WHERE started.entity='crm_intake_research_jobs'
                                      AND started.entity_id=j.id
                                      AND started.field='domain_resolution_started'),
                                   j.updated_at))
                    AND NOT EXISTS(SELECT 1 FROM change_log l
                                   WHERE l.entity='crm_intake_research_jobs'
                                     AND l.entity_id=j.id
                                     AND l.field='source_evidence_recovery')
                    THEN 'source_evidence_recovery'
                    ELSE 'corrected_intake_inputs_recovery' END recovery_field
           FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_customer_intake i ON i.id=j.intake_id
           WHERE j.status='needs_human'
             AND j.last_error IN
               ('company_name_or_country_insufficient',
                'company_name_insufficient','country_missing',
                'official_company_domain_unverified')
             AND i.status='created_hold' AND c.excluded=1
             AND c.status='待背调' AND c.source_primary='Customer Intake'
             AND c.exclude_reason=? AND COALESCE(c.merged_into,'')=''
             AND (
               (
                 (COALESCE(TRIM(c.domain),'')<>'')
                 OR (
                   length(trim(COALESCE(c.name,'')))>=5
                   AND COALESCE(TRIM(c.country),'')<>''
                   AND (
                     (j.last_error='company_name_or_country_insufficient'
                      AND EXISTS(SELECT 1 FROM change_log l
                                 WHERE l.entity='customers' AND l.entity_id=c.id
                                   AND l.field IN ('name','country')
                                   AND l.changed_at>=j.updated_at))
                     OR (j.last_error='company_name_insufficient'
                         AND EXISTS(SELECT 1 FROM change_log l
                                    WHERE l.entity='customers' AND l.entity_id=c.id
                                      AND l.field='name' AND l.changed_at>=j.updated_at))
                     OR (j.last_error='country_missing'
                         AND EXISTS(SELECT 1 FROM change_log l
                                    WHERE l.entity='customers' AND l.entity_id=c.id
                                      AND l.field='country' AND l.changed_at>=j.updated_at))
                   )
                 )
               )
               AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                   AND l.field='corrected_intake_inputs_recovery')
               OR (
                 j.last_error='official_company_domain_unverified'
                 AND length(trim(COALESCE(c.name,'')))>=5
                 AND COALESCE(TRIM(c.country),'')<>''
                 AND json_valid(i.evidence_json)
                 AND json_array_length(i.evidence_json)>0
                 AND EXISTS(SELECT 1 FROM change_log l
                            WHERE l.entity='crm_customer_intake'
                              AND l.entity_id=i.id AND l.field='evidence_urls'
                              AND l.changed_at>=COALESCE(
                                (SELECT MAX(started.changed_at) FROM change_log started
                                 WHERE started.entity='crm_intake_research_jobs'
                                   AND started.entity_id=j.id
                                   AND started.field='domain_resolution_started'),
                                j.updated_at))
                 AND NOT EXISTS(SELECT 1 FROM change_log l
                                WHERE l.entity='crm_intake_research_jobs'
                                  AND l.entity_id=j.id
                                  AND l.field='source_evidence_recovery')
               )
             )
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),30)))
    )).fetchall()
    recovered=[]
    for row in rows:
        now=now_str()
        field=str(row["recovery_field"] or "corrected_intake_inputs_recovery")
        changed=(repository.recovery_query("requeue_corrected_intake_inputs_1",(now,now,row["id"],row["last_error"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,last_error='new_intake_input_retry',
                   updated_at=?
               WHERE id=? AND status='needs_human' AND last_error=?""",
            (now,now,row["id"],row["last_error"])
        )).rowcount
        if changed:
            import services as SV
            is_evidence=field=="source_evidence_recovery"
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],field,
                row["last_error"],
                "one_new_source_evidence_research_attempt" if is_evidence
                else "one_new_input_research_attempt",
                reason=("外部 Agent 新增来源证据链接；只追加一次官网核验，保留原尝试次数、"
                        "客户技术暂挂、第一方证明门禁和人工审批" if is_evidence else
                        "客户官网候选或公司身份资料出现实质补充；只追加一次研究，"
                        "保留原尝试次数、技术暂挂、来源核验和邮箱人工审批"),
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_card_country_hint_once(conn, *, limit=5,repository=None):
    """Unstick name-only historical cards after the old country_missing stop.

    Requeue only a never-sent exact-card-origin customer with an unambiguous
    business ccTLD; do not set country, domain, tz or contact flags here.
    The normal domain resolver must still fetch first-party evidence.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_card_country_hint_once_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,80)))) if repository else conn.execute("""SELECT j.id,j.customer_id,j.attempts
         FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.last_error='country_missing'
           AND j.attempts<?
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=?)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id AND l.field='card_country_hint_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id AND
                 (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at,j.id LIMIT ?""",
         (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,80))))).fetchall()
    retried=[]
    import services as SV
    for row in rows:
        hint=_original_card_country_hint(conn,row["customer_id"],repository=repository)
        if not hint:continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_card_country_hint_once_1",(stamp,CARD_COUNTRY_HINT_RECOVERY_VERSION,stamp,
                row["id"],MAX_ATTEMPTS)) if repository else conn.execute("""UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,last_error=?,updated_at=?
               WHERE id=? AND status='needs_human'
                 AND last_error='country_missing' AND attempts<?""",
               (stamp,CARD_COUNTRY_HINT_RECOVERY_VERSION,stamp,
                row["id"],MAX_ATTEMPTS))).rowcount
        if not changed:continue
        SV.log_change(conn,"crm_intake_research_jobs",row["id"],
                      "card_country_hint_research_retry",
                      "country_missing_zero_search",
                      "one_bounded_independent_official_site_verification",
                      reason=(CARD_COUNTRY_HINT_RECOVERY_VERSION+
                        "; printed original card email host "+hint["domain"]+
                        " suggests a country SEARCH HINT only; only a fetched"
                        " exact company homepage can establish the CRM field;"
                        " no sender, draft, DNC or approvals modified"),
                      actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        retried.append(row["customer_id"])
        if len(retried)>=limit:break
    return retried


def requeue_unresearched_country_once(conn, *, limit=5,repository=None):
    """Unstick original-card country_missing even without a ccTLD hint.

    Old jobs stopped before making a SINGLE search. This is a bounded,
    auditable replay of the *research* lane only, never a license to send
    or change customer status. Original-source identity remains mandatory.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_unresearched_country_once_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,80)))) if repository else conn.execute("""SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         JOIN crm_customer_intake i ON i.id=j.intake_id
         WHERE j.status='needs_human' AND j.last_error='country_missing'
           AND j.attempts < ? AND i.status='created_hold'
           AND length(trim(COALESCE(c.name,'')))>=5
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=?)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='countryless_official_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.approved_at IS NOT NULL
                      OR e.scheduled_at IS NOT NULL
                      OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at,j.id LIMIT ?""",
         (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,80))))).fetchall()
    import services as SV
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_unresearched_country_once_1",(stamp,stamp,row["id"],MAX_ATTEMPTS)) if repository else conn.execute("""UPDATE crm_intake_research_jobs
             SET status='retry',due_at=?,last_error='countryless_official_research_v1',
                 updated_at=?
             WHERE id=? AND status='needs_human'
               AND last_error='country_missing' AND attempts<?""",
             (stamp,stamp,row["id"],MAX_ATTEMPTS))).rowcount
        if not changed:continue
        SV.log_change(conn,"crm_intake_research_jobs",row["id"],
                      "countryless_official_research_retry",
                      "country_missing_zero_search","independent_site_evidence_search",
                      reason=("countryless_official_research_v1: previous country_missing "
                              "blocked all search calls; bounded company-name and "
                              "original-card domain/source lookups now allowed. "
                              "No asserted country, MX, recipient or send grant."),
                      actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
        if len(recovered)>=limit:break
    return recovered


def requeue_card_direct_site_once(conn, *, limit=3,repository=None):
    """One additional bounded attempt for poisoned text-search-only results.

    The previous country-missing run had no website fetch and old searches
    never fetched the EXACT original card mail host. The new path does a
    strict SSRF-guarded first-party site fetch, not another broad search.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_card_direct_site_once_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,40)))) if repository else conn.execute("""SELECT j.id,j.customer_id,j.result_json
         FROM crm_intake_research_jobs j
         JOIN customers c ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.attempts>=?
           AND j.last_error='official_company_domain_unverified'
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=?)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id AND l.field='card_direct_site_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at,j.id LIMIT ?""",
         (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*8,40))))).fetchall()
    retried=[]
    import services as SV
    for row in rows:
        hint=_original_card_country_hint(conn,row["customer_id"],repository=repository)
        if not hint:continue
        try: payload=json.loads(row["result_json"] or "{}")
        except (TypeError,ValueError):continue
        history=payload.get("domain_resolution_attempts") or []
        if not isinstance(history,list) or len(history)<2:continue
        if not any(isinstance(a,dict) and a.get("reason")=="country_missing"
                   for a in history):
            continue
        if not any(isinstance(a,dict) and
                   a.get("reason")=="official_company_domain_unverified"
                   and a.get("source_fetches") in (None,0,"0")
                   for a in history):
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_card_direct_site_once_1",(stamp,CARD_DIRECT_SITE_RECOVERY_VERSION,stamp,row["id"])) if repository else conn.execute("""UPDATE crm_intake_research_jobs
                SET status='retry',due_at=?,last_error=?,updated_at=?
                WHERE id=? AND status='needs_human'
                  AND last_error='official_company_domain_unverified'""",
                (stamp,CARD_DIRECT_SITE_RECOVERY_VERSION,stamp,row["id"]))).rowcount
        if not changed:continue
        SV.log_change(conn,"crm_intake_research_jobs",row["id"],
                      "card_direct_site_research_retry",
                      "search_results_unrelated_zero_card_site_fetch",
                      "single_original_card_domain_site_fetch",
                      reason=(CARD_DIRECT_SITE_RECOVERY_VERSION+
                        "; exact original card email host "+hint["domain"]+
                        " as an unverified public HTTPS candidate; first-party"
                        " identity confirmation required; existing job attempts"
                        " not reset and no email, SMTP or approval changed"),
                      actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        retried.append(row["customer_id"])
        if len(retried)>=limit:break
    return retried


def requeue_card_fakeip_doh_once(conn, *, limit=2,repository=None):
    """One safe recovery after an exact card HTTPS fetch hit TUN Fake-IP DNS.

    No private subnet is eligible; the resolver now requires two independent
    public DoH answers and pins a globally-routable agreed IP with TLS SNI.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_card_fakeip_doh_once_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*6,30)))) if repository else conn.execute("""SELECT j.id,j.customer_id,j.result_json
         FROM crm_intake_research_jobs j JOIN customers c
           ON c.id=j.customer_id
         WHERE j.status='needs_human' AND j.attempts>=?
           AND j.last_error='official_company_domain_unverified'
           AND trim(COALESCE(c.country,''))=''
           AND trim(COALESCE(c.domain,''))=''
           AND c.source_primary='Customer Intake'
           AND COALESCE(c.merged_into,'')=''
           AND ((c.excluded=1 AND c.status='待背调'
                 AND c.exclude_reason=?)
             OR (c.excluded=0 AND c.status='待开发'
                 AND EXISTS(SELECT 1 FROM change_log l
                   WHERE l.entity='crm_intake_trial_jobs'
                   AND l.entity_id=c.id
                   AND l.field='card_independent_website_recovery')))
           AND EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='card_direct_site_research_retry')
           AND NOT EXISTS(SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='card_fakeip_doh_research_retry')
           AND NOT EXISTS(SELECT 1 FROM email_outbox e
               WHERE e.customer_id=c.id
                 AND (e.sent_at IS NOT NULL OR e.smtp_message_id IS NOT NULL))
         ORDER BY j.updated_at,j.id LIMIT ?""",
         (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit)*6,30))))).fetchall()
    retried=[]
    import services as SV
    for row in rows:
        hint=_original_card_country_hint(conn,row["customer_id"],repository=repository)
        if not hint:continue
        try: payload=json.loads(row["result_json"] or "{}")
        except (TypeError,ValueError):continue
        history=payload.get("domain_resolution_attempts") or []
        if not isinstance(history,list):continue
        precise="https://"+hint["domain"]+"/"
        if not any(
                isinstance(a,dict)
                and any(isinstance(s,dict)
                        and s.get("url")==precise
                        and s.get("error_code")==
                        "evidence_dns_resolved_non_public_address"
                        for s in (a.get("source_evidence") or []))
                for a in history):
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_card_fakeip_doh_once_1",(stamp,CARD_FAKEIP_DOH_RECOVERY_VERSION,stamp,row["id"])) if repository else conn.execute("""UPDATE crm_intake_research_jobs
                SET status='retry',due_at=?,last_error=?,updated_at=?
                WHERE id=? AND status='needs_human'
                  AND last_error='official_company_domain_unverified'""",
                (stamp,CARD_FAKEIP_DOH_RECOVERY_VERSION,stamp,row["id"]))).rowcount
        if not changed:continue
        SV.log_change(conn,"crm_intake_research_jobs",row["id"],
                      "card_fakeip_doh_research_retry",
                      "exact_business_card_site_nonpublic_dns",
                      "single_double_verified_public_doh_fetch",
                      reason=(CARD_FAKEIP_DOH_RECOVERY_VERSION+
                        "; old card domain "+hint["domain"]+
                        " could not be read due to non-public DNS;"
                        " this retry permits only 198.18/15 Fake-IP with"
                        " two agreed, global DoH A answers and pinned TLS."
                        " Existing historical attempts, audit, recipient"
                        " and human approval remain unchanged"),
                      actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        retried.append(row["customer_id"])
        if len(retried)>=limit:break
    return retried


def requeue_official_403_www_recovery(conn, *, limit=8,repository=None):
    """One bounded second research STRATEGY for intake-only HTTP 403 failures.

    Prior failed attempts remain recorded; do not blindly reset the research
    budget, bypass official source checks or override the technical hold.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_403_www_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=?
             AND j.last_error LIKE '%403%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_www_403_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_403_www_recovery_1",(now_str(),now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',due_at=?,
               last_error='official_www_variant_research_retry',updated_at=?
               WHERE id=? AND status='needs_human' AND last_error LIKE '%403%'""",
            (now_str(),now_str(),row["id"]))).rowcount
        if changed:
            import services as SV
            SV.log_change(conn,"crm_intake_research_jobs",row["id"],
                          "official_www_403_recovery",
                          "blocked_403_after_3_attempts","one_strategy_variant_retry",
                          reason="仅用相同公司官网www变体尝试一次；不解除禁联或技术暂挂",
                          actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_official_sitemap_recovery(conn, *, limit=8,repository=None):
    """One new strategy revision for formerly exhausted HTTP 403 intakes.

    The earlier www recovery is already exhausted. The next Worker run uses
    a bounded official sitemap/robots subpage discovery path. No customer
    unhold, mail, or verified-contact mutation happens in this reconciler.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_sitemap_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=?
             AND j.last_error LIKE '%403%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='official_www_403_recovery')
             AND NOT EXISTS(SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                 AND l.field='official_sitemap_403_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_sitemap_recovery_1",(now_str(),now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='official_sitemap_subpage_retry',updated_at=?
               WHERE id=? AND status='needs_human'
                 AND last_error LIKE '%403%'""",
            (now_str(),now_str(),row["id"]))).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "official_sitemap_403_recovery",
                "403_after_www_attempt","bounded_sitemap_subpages_once",
                reason="官网robots/sitemap发现同域候选页；仅成功抓取HTML可作为证据",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_official_oversize_recovery(conn, *, limit=8,repository=None):
    """Once-only worker recovery for pages rejected by the obsolete 256 KiB cap.

    No engineer-initiated research, new source, suppression change, attempt
    reset, promotion or draft is authorized here. Future scheduled CRM workers
    may retry ONE time under the new 1 Mi-character strict fetch ceiling.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_oversize_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=?
             AND j.last_error LIKE '%official document exceeds size cap%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_oversize_research_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_oversize_recovery_1",(now_str(),OVERSIZE_RESEARCH_RECOVERY_VERSION,now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
                 status='retry',due_at=?,last_error=?,updated_at=?
               WHERE id=? AND status='needs_human'
                 AND last_error LIKE '%official document exceeds size cap%'""",
            (now_str(),OVERSIZE_RESEARCH_RECOVERY_VERSION,now_str(),row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "official_oversize_research_recovery",
                "old_256k_ceiling_exhausted",OVERSIZE_RESEARCH_RECOVERY_VERSION,
                reason="仅允许官网原始文档体积上限变更后追加一次受控研究；"
                       "旧尝试次数、真实第一方证据要求、客户技术暂挂及邮件审批均保留",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_official_semantic_extraction_recovery(conn, *, limit=8,repository=None):
    """Recover once when raising the old size cap already failed.

    This is a materially different full-response semantic-HTML strategy:
    stream the complete bounded official document and omit script/style
    payload, preserving visible evidence and links. Only jobs with the
    earlier one-time oversize recovery are eligible; never reset attempts
    or create a recipient/outbound message from this engineering change.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_semantic_extraction_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='needs_human' AND j.attempts>=?
             AND j.last_error LIKE '%official document exceeds size cap%'
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
               SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_oversize_research_recovery')
             AND NOT EXISTS(
               SELECT 1 FROM change_log l WHERE
                 l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_semantic_extraction_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),30)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_semantic_extraction_recovery_1",(now_str(),SEMANTIC_EXTRACT_RECOVERY_VERSION,now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
                 status='retry',due_at=?,last_error=?,updated_at=?
               WHERE id=? AND status='needs_human'
                 AND last_error LIKE '%official document exceeds size cap%'""",
            (now_str(),SEMANTIC_EXTRACT_RECOVERY_VERSION,now_str(),row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "official_semantic_extraction_recovery",
                "large_page_after_old_size_recovery",
                SEMANTIC_EXTRACT_RECOVERY_VERSION,
                reason="原体积上限提升策略仍失败；改用有界流式完整读取并过滤非可见脚本样式，"
                       "仅增加一次官网研究机会；保留尝试记录、技术禁发和审批门禁",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_exhausted_official_gateway_discovery(conn, *, limit=5,repository=None):
    """One distinct sitemap/link expansion for intake with no email hints.

    A completed five-page crawl may discover an official company identity but
    miss a public mailbox. New strategy fetches bounded linked/sitemap HTML.
    Never infer addresses or lift contact/customer holds in the reconciler.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_exhausted_official_gateway_discovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(limit,15)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence') AS INTEGER)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                SELECT 1 FROM contacts ct WHERE ct.customer_id=j.customer_id
                  AND ct.email IS NOT NULL AND trim(ct.email)<>'')
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs' AND l.entity_id=j.id
                  AND l.field='exhausted_gateway_sitemap_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(limit,15)))
    )).fetchall()
    done=[]
    for row in rows:
        timestamp=now_str()
        changed=(repository.recovery_query("requeue_exhausted_official_gateway_discovery_1",(timestamp,timestamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=?,last_error='intake_gateway_sitemap_retry',updated_at=?
               WHERE id=? AND status='done'""",
            (timestamp,timestamp,row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "exhausted_gateway_sitemap_recovery",
                "official_category_no_corporate_mailbox",
                "one_bounded_independent_sitemap_channel_discovery",
                reason="官网已确认但无任何企业邮箱：对官网导航/站点地图执行一次"
                       "不同策略的有限补查；保持MX、禁联和发信审批门禁",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            done.append(row["customer_id"])
    return done


def requeue_official_gateway_after_contact_gap(conn, *, limit=8,repository=None):
    """Once-only, bounded first-party recrawl after a *completed* research job.

    A completed homepage/product scan may have found business relevance but
    missed a public company email because its product-detail page consumed the
    scarce page slot. Revisit only held customer intakes with the specific
    no-email first-touch error. Do not reset attempt counters, create drafts,
    lift holds, or accept an unverified email submitted by an Agent.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_gateway_after_contact_gap_0",(MAX_ATTEMPTS-1,INTAKE.HOLD,max(1,min(int(limit),20)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts BETWEEN 1 AND ?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence') AS INTEGER)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL AND trim(ct.email)<>''
                   AND ct.source LIKE 'Agent官网研究:https://%')
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_gateway_navigation_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS-1,INTAKE.HOLD,max(1,min(int(limit),20)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_gateway_after_contact_gap_1",(now_str(),"official_gateway_navigation_retry_v1",now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,last_error=?,
                   updated_at=?
               WHERE id=? AND status='done'""",
            (now_str(),"official_gateway_navigation_retry_v1",now_str(),row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "official_gateway_navigation_recovery",
                "completed_research_without_official_email",
                "one_bounded_recrawl_product_overview_first",
                reason="首次官网采集完成但首封缺官方邮箱；仅按公开同域导航重新取证一次，"
                       "原研究次数、联系禁令、MX及人工审批不变",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_official_deep_navigation_after_gateway_gap(conn, *, limit=8,repository=None):
    """One final five-page strategy after the three-page contact retry.

    Only independently fetched first-party pages qualify as new evidence.
    Preserve the entire attempt count, contact suppression and draft gates.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_deep_navigation_after_gateway_gap_0",(MAX_ATTEMPTS-1,INTAKE.HOLD,max(1,min(int(limit),20)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence') AS INTEGER)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_gateway_navigation_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_deep_navigation_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL AND trim(ct.email)<>''
                   AND ct.source LIKE 'Agent官网研究:https://%')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS-1,INTAKE.HOLD,max(1,min(int(limit),20)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_official_deep_navigation_after_gateway_gap_1",(now_str(),"official_deep_navigation_retry_v1",now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,last_error=?,updated_at=?
               WHERE id=? AND status='done'""",
            (now_str(),"official_deep_navigation_retry_v1",now_str(),row["id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "official_deep_navigation_recovery",
                "three_page_navigation_no_official_mailbox",
                "one_five_page_official_crawl",
                reason="仅在原有两轮官网取证均缺公开邮箱时受控扩大为5页；"
                       "不重置尝试次数，不覆盖技术禁发/人工审批/联系人证明",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            recovered.append(row["customer_id"])
    return recovered


def requeue_locale_footer_contact_gap(conn, *, limit=3,repository=None):
    """One official localized-homepage crawl after missing a known email hint.

    The initial crawl may start on /en/company/about.html and spend the page
    budget on /en/products, never fetching the /en/ homepage's footer.
    This is a new *navigation strategy*, not permission to accept imported
    emails or bypass MX/hard DNC/approval. A one-time audit marker ensures
    that a missing mailbox does not produce an infinite research loop.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_locale_footer_contact_gap_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence')
                      AS INTEGER)>0
             AND t.stage IN ('auto_deferred_no_contact',
                             'contact_research_pending','needs_human')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
               SELECT 1 FROM json_each(j.result_json,'$.official_findings') f
               WHERE json_valid(f.value)
                 AND (
                   lower(json_extract(f.value,'$.site')) LIKE 'https://%/en/%'
                   OR lower(json_extract(f.value,'$.site')) LIKE 'https://%/vi/%'
                   OR lower(json_extract(f.value,'$.site')) LIKE 'https://%/fr/%'
                   OR lower(json_extract(f.value,'$.site')) LIKE 'https://%/de/%'
                   OR lower(json_extract(f.value,'$.site')) LIKE 'https://%/es/%')
             )
             AND EXISTS (
               SELECT 1 FROM contacts hint
               WHERE hint.customer_id=j.customer_id
                 AND hint.email IS NOT NULL
                 AND hint.source LIKE 'External Agent API:%'
                 AND hint.verify_note='external_agent_unverified_needs_research'
                 AND hint.verify_result='待核验'
                 AND hint.is_do_not_send IN (0,1)
             )
             AND NOT EXISTS (
               SELECT 1 FROM contacts verified
               WHERE verified.customer_id=j.customer_id
                 AND verified.email IS NOT NULL
                 AND verified.source LIKE 'Agent官网研究:https://%'
                 AND verified.verify_result='通过' AND verified.email_mx=1
             )
             AND NOT EXISTS (
               SELECT 1 FROM change_log l
               WHERE l.entity='crm_intake_research_jobs'
                 AND l.entity_id=j.id
                 AND l.field='official_locale_homepage_recovery'
             )
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_locale_footer_contact_gap_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='official_locale_homepage_retry',
                   updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not changed:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "official_locale_homepage_recovery",
            "official_locale_article_without_email_proof",
            "one_localized_homepage_footer_crawl",
            reason="已有独立公司官网且网页使用多语言路径，但旧爬虫未优先"
                   "核验语言首页公开联系方式。一次性恢复该导航策略，"
                   "不采信外部邮箱本身、不放行MX/禁联/人工审批",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_rendered_locale_footer_gap(conn, *, limit=2,repository=None):
    """One JS-rendered visible-DOM rescue after failed static locale-home crawl.

    Only rows that already independently established the company domain, have
    an audited previous localized-homepage attempt, and lack corroborated
    company mailboxes may use the isolated browser strategy. No DNC or
    outbound status changes; a missing browser causes an audited failed
    strategy instead of unbounded retries.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_rendered_locale_footer_gap_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND t.stage IN ('auto_deferred_no_contact',
                             'contact_research_pending')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_locale_homepage_recovery')
             AND NOT EXISTS(
                SELECT 1 FROM change_log l
                WHERE l.entity='crm_intake_research_jobs'
                  AND l.entity_id=j.id
                  AND l.field='official_rendered_footer_recovery')
             AND EXISTS(
                SELECT 1 FROM contacts hint
                WHERE hint.customer_id=j.customer_id
                  AND hint.email IS NOT NULL
                  AND hint.source LIKE 'External Agent API:%'
                  AND hint.verify_note='external_agent_unverified_needs_research'
                  AND hint.verify_result='待核验'
                  AND hint.is_do_not_send IN (0,1))
             AND NOT EXISTS(
                SELECT 1 FROM contacts verified
                WHERE verified.customer_id=j.customer_id
                  AND verified.email IS NOT NULL
                  AND verified.source LIKE 'Agent官网研究:https://%'
                  AND verified.verify_result='通过'
                  AND verified.email_mx=1)
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))
    )).fetchall()
    out=[]
    for row in rows:
        stamp=now_str()
        updated=(repository.recovery_query("requeue_rendered_locale_footer_gap_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='official_rendered_footer_retry',
               updated_at=? WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not updated:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "official_rendered_footer_recovery",
            "static_localized_landing_has_no_published_mailbox",
            "one_visible_browser_dom_confirmation",
            reason="静态英文/本地语言首页未捕获邮件，但与浏览器可见信息"
                   "可能不一致；只使用独立短时浏览器确认实际可见、"
                   "同域官网企业邮箱，不解除历史禁联/MX及人工审批",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        out.append(row["customer_id"])
    return out


def requeue_fake_ip_render_recovery(conn, *, limit=2,repository=None):
    """One repair attempt for a browser run blocked by VPN Fake-IP DNS.

    Grounded exclusively in saved autonomous Worker diagnostics. Do not reset
    the normal research counter, import an unverified address, alter exclusions
    or loop on a real private-IP/DoH failure.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_fake_ip_render_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND t.stage IN ('auto_deferred_no_contact',
                             'contact_research_pending')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_rendered_footer_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_fakeip_dns_recovery')
             AND EXISTS(
                 SELECT 1
                 FROM json_each(j.result_json,'$.imported_mailbox_attempts') a,
                      json_each(a.value,'$.rendered_browser_errors') e
                 WHERE json_extract(e.value,'$.error')
                       LIKE '%non-public DNS address%')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),10)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        if not (repository.recovery_query("requeue_fake_ip_render_recovery_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='official_fakeip_doh_retry',updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"])
        )).rowcount:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "official_fakeip_dns_recovery",
            "rendered_dom_blocked_by_nonpublic_dns",
            "one_fakeip_verified_public_doh_browser_retry",
            reason="本机TUN/代理DNS可能将公网域名映射成198.18/15；"
                   "只允许经双公共DoH证实的真实公网域名继续浏览器核验。"
                   "未知私网IP仍禁用，邮箱/MX/禁联和审批门禁不变",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_browser_startup_timeout_recovery(conn, *, limit=2,repository=None):
    """One short-lived browser restart after an audited cold-start timeout.

    This repairs headless startup timing under launchd, not a failure of
    first-party evidence. The browser retry is strictly once per intake job.
    It does not change source provenance, contact verification, or send gates.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_browser_startup_timeout_recovery_0",(MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),5)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN customers c ON c.id=j.customer_id
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND t.stage IN ('auto_deferred_no_contact','contact_research_pending')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.domain IS NOT NULL AND trim(c.domain)<>''
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_fakeip_dns_recovery')
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_chromium_startup_recovery')
             AND EXISTS(
                 SELECT 1 FROM json_each(
                     j.result_json,'$.imported_mailbox_attempts') a,
                     json_each(a.value,'$.rendered_browser_errors') e
                 WHERE json_extract(e.value,'$.error')
                       LIKE '%isolated Chromium startup timeout%')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(int(limit),5)))
    )).fetchall()
    out=[]
    for row in rows:
        stamp=now_str()
        updated=(repository.recovery_query("requeue_browser_startup_timeout_recovery_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
               status='retry',due_at=?,
               last_error='official_chromium_coldstart_retry',
               updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not updated:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "official_chromium_startup_recovery",
            "short_headless_startup_timeout",
            "one_longer_isolated_browser_startup",
            reason="正式Worker临时Chromium启动超过原5秒限制，"
                   "只重新执行一次提高启动上限后的可见DOM核验；"
                   "不修改邮箱来源、不放行MX/禁联或自动发送",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        out.append(row["customer_id"])
    return out


def requeue_official_sector_evidence_gap(conn, *, limit=3,repository=None):
    """One category/sector-page recrawl for a proven first-party site.

    This specifically repairs a 5-page crawl that spent its category budget
    on generic overview, news and hiring links, leaving a true official
    first-touch company at "company_category_not_established". The improved
    crawler now prioritizes sector pages plus precise branded AO grades.
    Neither company/channel proof nor contact verification is bypassed.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_official_sector_evidence_gap_0",(INTAKE.HOLD,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done'
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND COALESCE(trim(c.domain),'')<>''
             AND json_valid(j.result_json)
             AND CAST(json_extract(
                    j.result_json,'$.official_evidence') AS INTEGER)>0
             AND EXISTS(
                 SELECT 1 FROM json_each(
                     j.result_json,'$.official_findings') f
                 WHERE COALESCE(json_array_length(
                         f.value,'$.product_matches'),0)=0
                   AND COALESCE(json_array_length(
                         f.value,'$.application_keywords'),0)=0)
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='official_sector_catalogue_recovery')
           ORDER BY j.updated_at DESC,j.id LIMIT ?""",
        (INTAKE.HOLD,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_official_sector_evidence_gap_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET
                   status='retry',due_at=?,
                   last_error='official_sector_catalogue_retry',
                   updated_at=?
               WHERE id=? AND status='done'""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not changed:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "official_sector_catalogue_recovery",
            "generic_company_pages_no_product_category",
            "one_sector_first_party_grade_crawl",
            reason="已确认官网与企业身份，旧5页采集却将额度用在综合页/"
                   "新闻/招聘而错过官网行业产品目录；使用新版真实官网"
                   "产品页优先规则与精确品牌AO牌号映射补查一次。"
                   "不推定采购需求、不清除历史研究记录、不开放发信。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_automatic_contact_refresh(conn, *, limit=3, current=None,repository=None):
    """Bounded short-horizon first-party recheck, then evidence-exhaustion exit.

    No engine-side prospect data is invented. No contact or exclusion is
    released. Previous attempts and every recovery decision stay auditable.
    This is a new monthly evidence-check, not a reset of the initial budget.
    """
    repository=_recovery_repo(conn,repository)
    current=current or _now()
    stamp=current.strftime("%Y-%m-%d %H:%M:%S")
    rows=(repository.recovery_query("requeue_automatic_contact_refresh_0",(stamp,stamp,MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(limit,10)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id,t.next_attempt_at FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE t.stage='auto_deferred_no_contact'
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND (t.next_attempt_at<=?
                  OR (t.next_attempt_at>datetime(?,'+2 days')
                      AND NOT EXISTS(
                          SELECT 1 FROM change_log l
                          WHERE l.entity='crm_intake_research_jobs'
                            AND l.entity_id=j.id
                            AND l.field='legacy_contact_cooldown_recovery')))
             AND (SELECT COUNT(*) FROM change_log l
                  WHERE l.entity='crm_intake_research_jobs'
                    AND l.entity_id=j.id
                    AND l.field='periodic_official_contact_refresh')<2
             AND j.status IN ('done','needs_human') AND j.attempts>=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence')
                      AS INTEGER)>0
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct WHERE ct.customer_id=j.customer_id
                 AND ct.email IS NOT NULL AND trim(ct.email)<>''
                 AND ct.source LIKE 'Agent官网研究:https://%')
           ORDER BY t.next_attempt_at,j.id LIMIT ?""",
        (stamp,stamp,MAX_ATTEMPTS,INTAKE.HOLD,max(1,min(limit,10)))
    )).fetchall()
    recovered=[]
    for row in rows:
        changed=(repository.recovery_query("requeue_automatic_contact_refresh_1",(stamp,now_str(),row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',
               due_at=?,last_error='periodic_official_contact_refresh',
               updated_at=?
               WHERE id=? AND status IN ('done','needs_human')""",
            (stamp,now_str(),row["id"])
        )).rowcount
        if not changed:
            continue
        scheduled=(current+dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        (repository.recovery_query("requeue_automatic_contact_refresh_2",(scheduled,now_str(),row["customer_id"])) if repository else conn.execute(
            """UPDATE crm_intake_trial_jobs
               SET stage='contact_research_pending',
                   next_attempt_at=?,updated_at=?
               WHERE customer_id=? AND stage='auto_deferred_no_contact'
                 AND last_error='official_contact_missing_or_suppressed'""",
            (scheduled,now_str(),row["customer_id"])
        ))
        import services as SV
        if row["next_attempt_at"]>(
                current+dt.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"):
            SV.log_change(
                conn,"crm_intake_research_jobs",row["id"],
                "legacy_contact_cooldown_recovery",
                "old_30_day_delay","immediate_bounded_source_recheck",
                reason="已有官网客户不因旧30天排期长期沉默；"
                       "一手证据/MX/禁联及发信审批均保持原样",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "periodic_official_contact_refresh",
            "no_verified_corporate_mailbox","one_monthly_official_recrawl",
            reason="官网邮箱仅按短周期有限复核；新增证据即时重启，历史次数和来源保留，"
                   "不自动解除任何发信禁令，也不批准邮件",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def requeue_imported_mailbox_evidence(conn, *, limit=4,repository=None):
    """One immediate official attestation for newly imported company mailboxes.

    Evidence-bearing finished research may predate a third-party Agent mailbox
    submission; do not make that fresh clue wait 30 days. This is ONE audited
    additional official crawl, not a reset of the original research budget.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_imported_mailbox_evidence_0",(MAX_ATTEMPTS,INTAKE.HOLD,100)) if repository else conn.execute(
        """SELECT j.id AS job_id,j.customer_id,c.* FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence')
                      AS INTEGER)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (
                 SELECT 1 FROM contacts hint
                 WHERE hint.customer_id=j.customer_id
                   AND hint.email IS NOT NULL
                   AND hint.source LIKE 'External Agent API:%'
                   AND hint.verify_note='external_agent_unverified_needs_research'
                   AND hint.verify_result='待核验'
                   AND hint.is_do_not_send IN (0,1))
             AND NOT EXISTS (
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_evidence_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (MAX_ATTEMPTS,INTAKE.HOLD,100)
    )).fetchall()
    done=[]
    for row in rows:
        if len(done)>=max(1,min(int(limit),15)):
            break
        customer=dict(row)
        if not CONTACT._existing_unverified_company_mailboxes(conn,customer,repository=repository):
            continue
        if (repository.recovery_query("requeue_imported_mailbox_evidence_1",(row["customer_id"],)) if repository else conn.execute(
            """SELECT 1 FROM contacts ct
               WHERE ct.customer_id=? AND ct.email IS NOT NULL
                 AND ct.source LIKE 'Agent官网研究:https://%'
                 AND ct.verify_result NOT IN ('退信','无MX','语法非法','封禁')
               LIMIT 1""",(row["customer_id"],)
        )).fetchone():
            continue
        stamp=now_str()
        changed=(repository.recovery_query("requeue_imported_mailbox_evidence_2",(stamp,stamp,row["job_id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',due_at=?,
               last_error='imported_mailbox_official_confirmation',
               updated_at=? WHERE id=? AND status='done'""",
            (stamp,stamp,row["job_id"])
        )).rowcount
        if changed:
            import services as SV
            SV.log_change(
                conn,"crm_intake_research_jobs",row["job_id"],
                "imported_mailbox_evidence_recovery",
                "third_party_corporate_mailbox_unconfirmed",
                "one_bounded_official_source_confirmation",
                reason="外部补充了同域企业邮箱线索；优先自动核验官网实际公示，"
                       "不等30天，不直接解除禁发、不重置历史研究次数，"
                       "找不到则保留自动暂缓",
                actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
            done.append(row["customer_id"])
    return done


def requeue_imported_mailbox_sitemap_recovery(conn, *, limit=3,repository=None):
    """One final sitemap-aware official channel discovery after narrow-page miss.

    Only when a new same-domain imported mailbox remained unconfirmed after
    the prior audited targeted run. Never reset attempts, create a draft,
    lift a contact hold, or retry the same strategy indefinitely.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_imported_mailbox_sitemap_recovery_0",(MAX_ATTEMPTS+1,INTAKE.HOLD)) if repository else conn.execute(
        """SELECT j.id AS job_id,j.customer_id,c.* FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done' AND j.attempts>=?
             AND json_valid(j.result_json)
             AND CAST(json_extract(j.result_json,'$.official_evidence')
                      AS INTEGER)>0
             AND t.stage IN ('needs_human','contact_research_pending',
                             'auto_deferred_no_contact')
             AND t.last_error='official_contact_missing_or_suppressed'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake' AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND EXISTS (SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_evidence_recovery')
             AND NOT EXISTS (SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='imported_mailbox_sitemap_recovery')
             AND NOT EXISTS (
                 SELECT 1 FROM contacts ct
                 WHERE ct.customer_id=j.customer_id
                   AND ct.email IS NOT NULL
                   AND ct.source LIKE 'Agent官网研究:https://%'
                   AND ct.verify_result NOT IN ('退信','无MX','语法非法','封禁'))
           ORDER BY j.updated_at,j.id LIMIT 100""",
        (MAX_ATTEMPTS+1,INTAKE.HOLD)
    )).fetchall()
    requeued=[]
    for row in rows:
        if len(requeued)>=max(1,min(int(limit),10)):
            break
        if not CONTACT._existing_unverified_company_mailboxes(conn,dict(row),repository=repository):
            continue
        stamp=now_str()
        if not (repository.recovery_query("requeue_imported_mailbox_sitemap_recovery_1",(stamp,stamp,row["job_id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs SET status='retry',due_at=?,
               last_error='imported_mailbox_sitemap_source_verification',
               updated_at=? WHERE id=? AND status='done'""",
            (stamp,stamp,row["job_id"])
        )).rowcount:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["job_id"],
            "imported_mailbox_sitemap_recovery",
            "linked_page_mailbox_unconfirmed",
            "one_sitemap_and_official_services_recrawl",
            reason="已知邮箱官网核对仍未成功；改用官网服务链接及站点地图的"
                   "独立HTML证据有限补查，不直接采用外部Agent线索、"
                   "不解除禁联及邮件人工审批",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        requeued.append(row["customer_id"])
    return requeued


def _summary_md(result: dict, *, job_id: str, date: str):
    def clean(v, size=350):
        return re.sub(r"\s+", " ", str(v or "")).strip()[:size]

    lines = [
        REPORT_MARKER,
        f"任务：{job_id}；完成时间：{date}；研究状态：{clean(result.get('status'))}",
        "研究性质：只引用公司官方网页；产品匹配是初步线索，不证明客户有采购或更换供应商的需求。",
        "官网初筛不等于客户完整商业背调；技术性暂挂只用于防止未经门禁和人工审批就发信。"
        "已预选新客户可按独立首封准入规则继续核验官方邮箱/MX与真实禁联限制，"
        "不要求采购型号和具名采购人先得到证明。",
    ]
    for item in (result.get("official_findings") or [])[:3]:
        if item.get("company_type"):
            lines.append("官网行业分类（机器识别，待核验）："+clean(item["company_type"],120))
        for match in (item.get("product_matches") or [])[:8]:
            src = (match.get("evidence") or [{}])[0].get("source_url")
            lines.append("候选相关产品："+clean(match.get("product_code"),90)
                         +"；相关性："+clean(match.get("match_type"),60)
                         +("；证据："+clean(src,300) if src else ""))
        if item.get("application_keywords"):
            lines.append("官网应用关键词："+clean(", ".join(item["application_keywords"]),420))
    official = (result.get("official_evidence") or [])[:6]
    if official:
        lines.append("官网来源摘要（原文截取，非采购结论）：")
    for record in official:
        lines.append("- "+clean(record.get("source_url"),380)+
                     "： "+clean(record.get("excerpt"),450))
    lines.append(
        "联系人：新增待核验候选 "+
        str(int(result.get("created_count") or 0))+
        " 个；官网联系人均不具备自动发信权限。")
    if not official:
        lines.append("没有取得可引用的官网正文；应由人工核验或等后续研究重试。")
    return "\n".join(lines)


def _mark_failure(conn, job, reason, *, current,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake research connection mismatch")
    attempts=int(job["attempts"])
    # Missing essential identity or a confirmed domain collision will not
    # improve by repeating the same provider call with unchanged inputs.
    terminal = str(reason) in (
        "company_name_or_country_insufficient",
        "company_name_insufficient",
        "country_missing",
        "official_domain_conflicts_with_existing_customer",
    )
    recoverable_no_domain=(
        str(reason)=="official_company_domain_unverified"
        and job.get("last_error") in (
            "intake_domain_alias_retry","intake_domain_periodic_retry",
            "fresh_external_source_evidence","intake_localized_name_retry",
            "intake_korean_local_registry_retry",
            "intake_korean_card_context_retry",
            "intake_short_name_deep_site_retry",
            "intake_country_tld_prior_retry"))
    exhausted_periodic=(
        recoverable_no_domain
        and job.get("last_error")=="intake_domain_periodic_retry"
        and (repository.periodic_count(job["id"]) if repository else conn.execute(
            """SELECT COUNT(*) FROM change_log
               WHERE entity='crm_intake_research_jobs' AND entity_id=?
                 AND field='periodic_official_domain_refresh'""",
            (job["id"],)
        ).fetchone()[0])>=2)
    if exhausted_periodic:
        # Exit the active research queue; fresh external source evidence can
        # independently reactivate it. Never poll a failed exact query forever.
        state,due="evidence_exhausted",current.strftime("%Y-%m-%d %H:%M:%S")
    elif recoverable_no_domain:
        # A genuine lack of a first-party company domain does not require
        # the owner to research the lead. Recheck once after 24h unless new source evidence arrives sooner.
        state="auto_deferred"
        due=(current+dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    elif terminal or attempts >= MAX_ATTEMPTS:
        state,due="needs_human",current.strftime("%Y-%m-%d %H:%M:%S")
    else:
        state="retry"
        minutes=RETRY_MINUTES[min(attempts-1,len(RETRY_MINUTES)-1)]
        due=(current+dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    if repository:repository.fail(job,state,due,str(reason)[:450],now_str())
    else:conn.execute(
        """UPDATE crm_intake_research_jobs SET status=?,due_at=?,last_error=?,
           updated_at=? WHERE id=? AND status='running'""",
        (state,due,str(reason)[:450],now_str(),job["id"])
    )
    return state


def _domain_resolution_audit(result: dict) -> dict:
    """Keep a compact, explainable record of bounded domain discovery."""
    diagnostics=result.get("diagnostics") or {}
    if not isinstance(diagnostics,dict):
        diagnostics={}
    def small_int(value,cap):
        try:
            return max(0,min(int(value or 0),cap))
        except (TypeError,ValueError):
            return 0
    candidate_checks=[]
    for item in (diagnostics.get("candidate_checks") or [])[:3]:
        if not isinstance(item,dict):
            continue
        candidate_checks.append({
            key:item.get(key) for key in (
                "url","decision","preliminary_score","score","domain_match",
                "title_match","homepage_match","homepage_ratio",
                "email_domain_match","website_pages_checked",
            ) if key in item
        })
    source_evidence=[]
    for item in (diagnostics.get("source_evidence") or [])[:2]:
        if isinstance(item,dict):
            record={key:item.get(key) for key in
                    ("decision","candidate_count","name_ratio","error_type","error_code","fetch_attempted")
                    if key in item}
            # Query strings can contain signed tokens; retain the source path,
            # while the original URL remains in the access-controlled intake row.
            source_url=str(item.get("url") or "")
            record["url"]=source_url.split("?",1)[0].split("#",1)[0][:360]
            source_evidence.append(record)
    secondary_sources=[]
    for item in (diagnostics.get("secondary_source_candidates") or [])[:6]:
        if not isinstance(item,dict):
            continue
        # Search result alone is NOT a verified legal entity/product fact.
        url=str(item.get("url") or "").split("#",1)[0][:360]
        host=str(item.get("host") or "")[:120]
        if (url.startswith(("https://","http://")) and host
                and not any(x["host"]==host for x in secondary_sources)):
            secondary_sources.append({
                "url":url,"host":host,
                "verification":"search_result_hint_only",
            })
    rejected=[]
    for item in (diagnostics.get("rejected") or [])[:10]:
        if isinstance(item,dict):
            rejected.append({
                "url":str(item.get("url") or "")[:360],
                "reason":str(item.get("reason") or "")[:100],
                **({"score":item["score"]} if isinstance(item.get("score"),(int,float)) else {}),
            })
    return {
        "version":DOMAIN_SEARCH_VERSION,
        "card_country_hint_verified":bool(result.get("card_country_hint_verified")),
        "status":("verified" if result.get("ok") else
                  "candidate_only" if result.get("resolver_status")=="verified" else
                  str(result.get("resolver_status") or "unresolved")[:60]),
        "reason":str(result.get("reason") or "")[:120],
        "candidate_domain":str(result.get("candidate_domain") or
                                result.get("domain") or "")[:253],
        "search_calls":small_int(diagnostics.get("search_calls"),2),
        "search_results_seen":small_int(diagnostics.get("search_results_seen"),10),
        "unique_candidate_sites":small_int(diagnostics.get("unique_candidate_sites"),10),
        "site_checks":small_int(diagnostics.get("site_checks"),3),
        "source_fetches":small_int(diagnostics.get("source_fetches"),2),
        "source_fetch_cap":small_int(diagnostics.get("source_fetch_cap"),2),
        "source_evidence":source_evidence,
        "secondary_source_candidates":secondary_sources,
        "queries":[str(x)[:180] for x in (diagnostics.get("queries") or [])[:3]],
        "candidate_checks":candidate_checks,
        "rejected":rejected,
    }


RESEARCH_JSON_BUDGET = 15000


def _salient_first_party_excerpt(value, *, limit=650):
    """Retain product/application signals rather than site navigation."""
    raw=" ".join(str(value or "").split())
    if len(raw)<=limit:
        return raw
    keywords=(
        r"uv[- ]?stabili[sz]", r"light[- ]?stabili[sz]",
        r"flame[- ]?retard", r"hals[- ]?\d+",
        r"antioxid", r"additive[- ]?masterbatch",
        r"agricultur", r"masterbatch", r"compounds?",
    )
    for keyword in keywords:
        match=re.search(keyword,raw,re.I)
        if match:
            start=max(0,match.start()-100)
            return raw[start:start+limit]
    return raw[:limit]


def _bounded_research_json(payload: dict, *, max_chars=RESEARCH_JSON_BUDGET) -> str:
    """Never truncate serialized JSON mid-token.

    A first-party website may produce many keyword matches on 3-4 variants
    of the same domain. Persist a compact *valid* source-carrying record with
    business category and independent source URLs, not a syntactically broken
    prefix. The full fetched snippets are not required for trial eligibility.
    """
    def dump(obj):
        return json.dumps(obj,ensure_ascii=False,separators=(",",":"))

    raw=dump(payload)
    if len(raw)<=max_chars:
        return raw
    compact=dict(payload)
    compact["result_compacted"]=True
    findings=[]
    for item in (payload.get("official_findings") or [])[:3]:
        if not isinstance(item,dict):
            continue
        matches=[]
        for match in (item.get("product_matches") or [])[:8]:
            if not isinstance(match,dict):
                continue
            evidence=[]
            for entry in (match.get("evidence") or [])[:1]:
                if isinstance(entry,dict):
                    evidence.append({
                        k:entry[k] for k in (
                            "source_url","page_type","match_type",
                            "published_grade_alias","generic_grade_key",
                            "matched_terms",
                        ) if k in entry
                    })
            matches.append({
                "product_code":match.get("product_code"),
                "match_type":match.get("match_type"),
                "evidence":evidence,
            })
        findings.append({
            "site":item.get("site"),
            "company_type":item.get("company_type"),
            "product_matches":matches,
            "application_keywords":(item.get("application_keywords") or [])[:8],
            "pages_read":item.get("pages_read",0),
            "application_page_excerpts":[{
                "source_url":record.get("source_url"),
                "excerpt":_salient_first_party_excerpt(record.get("excerpt")),
                "evidence_type":record.get("evidence_type"),
                "buyer_purchase_proven":False,
            } for record in (item.get("application_page_excerpts") or [])[:1]
              if isinstance(record,dict)],
        })
    compact["official_findings"]=findings
    for round_ in range(5):
        raw=dump(compact)
        if len(raw)<=max_chars:
            return raw
        if round_==0:
            for f in findings:
                f["product_matches"]=f["product_matches"][:4]
        elif round_==1:
            for f in findings:
                for ex in f["application_page_excerpts"]:
                    ex["excerpt"]=ex["excerpt"][:340]
        elif round_==2:
            compact["domain_resolution_attempts"]=[
                {"version":x.get("version"),"status":x.get("status"),
                 "candidate_domain":x.get("candidate_domain")}
                for x in (compact.get("domain_resolution_attempts") or [])[-2:]
                if isinstance(x,dict)
            ]
            compact["imported_mailbox_attempts"]=[
                {"site":x.get("site"),"published_company_mailboxes_found":
                 x.get("published_company_mailboxes_found",0)}
                for x in (compact.get("imported_mailbox_attempts") or [])[:2]
                if isinstance(x,dict)
            ]
        elif round_==3:
            for f in findings:
                f["product_matches"]=f["product_matches"][:2]
                f["application_keywords"]=f["application_keywords"][:4]
        else:
            # The mandatory first-party source/category survives even an
            # unexpectedly large Provider result; never write partial JSON.
            compact["official_findings"]=[{
                "site":f.get("site"),
                "company_type":f.get("company_type"),
                "application_keywords":f.get("application_keywords",[])[:3],
                "product_matches":f.get("product_matches",[])[:1],
            } for f in findings[:2]]
    raw=dump(compact)
    if len(raw)<=max_chars:
        return raw
    # A maximal bounded diagnostic still needs to be valid and source-linked.
    return dump({
        "status":str(payload.get("status") or "")[:60],
        "created_contacts":payload.get("created_contacts",0),
        "official_evidence":payload.get("official_evidence",0),
        "official_findings":[{
            "site":str(f.get("site") or "")[:255],
            "company_type":str(f.get("company_type") or "")[:100],
            "application_keywords":[str(x)[:80]
                                    for x in f.get("application_keywords",[])[:3]],
        } for f in findings[:2]],
        "result_compacted":True,
        "research_only":True,"outbound_created":False,
    })


def requeue_invalid_research_json(conn, *, limit=3,repository=None):
    """Bounded autonomous repair for a completed 15k mid-string JSON truncation.

    Rerun the official website crawler only for an intact soft-intake hold,
    a failed first-touch category decision and zero drafted/sent messages.
    Never parse a broken fragment as proof, reset attempts, or change DNC.
    """
    repository=_recovery_repo(conn,repository)
    rows=(repository.recovery_query("requeue_invalid_research_json_0",(RESEARCH_JSON_BUDGET-100,INTAKE.HOLD,max(1,min(int(limit),8)))) if repository else conn.execute(
        """SELECT j.id,j.customer_id FROM crm_intake_research_jobs j
           JOIN crm_intake_trial_jobs t ON t.customer_id=j.customer_id
           JOIN customers c ON c.id=j.customer_id
           WHERE j.status='done'
             AND COALESCE(json_valid(j.result_json),0)=0
             AND length(j.result_json)>=?
             AND t.stage='needs_human'
             AND t.last_error='company_category_not_established'
             AND t.outbox_id IS NULL
             AND c.excluded=1 AND c.status='待背调'
             AND c.source_primary='Customer Intake'
             AND c.exclude_reason=?
             AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(
                 SELECT 1 FROM change_log l
                 WHERE l.entity='crm_intake_research_jobs'
                   AND l.entity_id=j.id
                   AND l.field='invalid_research_json_recovery')
           ORDER BY j.updated_at,j.id LIMIT ?""",
        (RESEARCH_JSON_BUDGET-100,INTAKE.HOLD,max(1,min(int(limit),8)))
    )).fetchall()
    recovered=[]
    for row in rows:
        stamp=now_str()
        changed=(repository.recovery_query("requeue_invalid_research_json_1",(stamp,stamp,row["id"])) if repository else conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status='retry',due_at=?,
                   last_error='invalid_research_json_retry',updated_at=?
               WHERE id=? AND status='done'
                 AND COALESCE(json_valid(result_json),0)=0""",
            (stamp,stamp,row["id"])
        )).rowcount
        if not changed:
            continue
        import services as SV
        SV.log_change(
            conn,"crm_intake_research_jobs",row["id"],
            "invalid_research_json_recovery",
            "completed_result_was_cut_inside_json_string",
            "one_source_preserving_valid_json_research",
            reason="旧版研究结果以15000字符硬截断，导致研究成功但"
                   "官网品类证据完全不可解析；新版结构化压缩后自动补查一次。"
                   "保留次数、审计、邮箱MX及人工审批门禁。",
            actor="lanjing_intake_research_worker",write_row=repository.recovery_audit if repository else None)
        recovered.append(row["customer_id"])
    return recovered


def _persist_domain_resolution(conn, job_id: str, result: dict,*,repository=None) -> list[dict]:
    """Persist only bounded diagnostics; never stores raw provider pages/snippets."""
    row=repository.job_payload(job_id) if repository else conn.execute(
        "SELECT result_json FROM crm_intake_research_jobs WHERE id=?",
        (job_id,),
    ).fetchone()
    payload={}
    if row:
        try:
            decoded=json.loads(row["result_json"] or "{}")
            if isinstance(decoded,dict):
                payload=decoded
        except (TypeError,ValueError):
            payload={}
    history=payload.get("domain_resolution_attempts")
    if not isinstance(history,list):
        history=[]
    history.append(_domain_resolution_audit(result))
    history=history[-MAX_ATTEMPTS:]
    payload["domain_resolution_attempts"]=history
    if repository:repository.save_domain_history(job_id,_bounded_research_json(payload))
    else:conn.execute(
        "UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
        (_bounded_research_json(payload),job_id),
    )
    return history


def _shared_source_hints(conn,job_id,cid,*,repository=None):
    # All incoming URLs are navigation hints only; source allowlist and
    # exact original profile validation happen in the shared collector.
    row=repository.job_payload(job_id) if repository else conn.execute("SELECT result_json FROM crm_intake_research_jobs WHERE id=?",(job_id,)).fetchone()
    try:data=json.loads(row[0] or "{}") if row else {}
    except (ValueError,TypeError):data={}
    urls=[]
    for a in data.get("domain_resolution_attempts") or []:
        if not isinstance(a,dict):continue
        for x in a.get("secondary_source_candidates") or []:
            if isinstance(x,dict) and isinstance(x.get("url"),str):urls.append(x["url"])
    for r in (repository.shared_hints(cid) if repository else conn.execute("SELECT evidence_json FROM crm_customer_intake WHERE customer_id=? ORDER BY created_at DESC LIMIT 6",(cid,))):
        try:values=json.loads(r[0] or "[]")
        except (ValueError,TypeError):values=[]
        if isinstance(values,list):urls.extend(x for x in values if isinstance(x,str))
    return list(dict.fromkeys(urls))[:12]


def _finish_shared_intake(conn,job,customer,result,original_reason,created,*,repository=None):
    import shared_business_evidence as SHARED
    from lanjing_intake_dependency_recovery import business_evidence
    row=repository.job_payload(job["id"]) if repository else conn.execute("SELECT result_json FROM crm_intake_research_jobs WHERE id=?",(job["id"],)).fetchone()
    try:prior=json.loads(row[0] or "{}") if row else {}
    except (ValueError,TypeError):prior={}
    if not isinstance(prior,dict):prior={}
    has_official=bool(prior.get("official_evidence") and prior.get("official_findings"))
    # An independently verified profile is NOT a successfully read website.
    # Preserve prior source evidence and its original status distinction.
    ready=bool(SHARED.stored(conn,customer,repository=repository)["ready"])
    state="done" if ready or has_official else "needs_human"
    reason=None if ready else ("shared_business_evidence_review:"+str(original_reason))[:450]
    if repository:repository.settle_shared(job,state,reason,now_str())
    else:conn.execute("UPDATE crm_intake_research_jobs SET status=?,last_error=?,updated_at=? WHERE id=? AND status='running'",(state,reason,now_str(),job["id"]))
    ready=business_evidence(conn,customer["id"],repository=repository)["ready"]
    basis="independent_business_ready" if SHARED.stored(conn,customer,repository=repository)["ready"] else "reused_official_evidence_ready" if ready else str(result.get("reason") or "independent_evidence_incomplete")
    SHARED.finish(conn,job,customer,ready=ready,reason=basis,official=has_official,repository=repository)
    if repository is None:conn.commit()
    return {"ok":True,"action":basis if ready else "business_evidence_review","customer_id":customer["id"],"enqueued":created,"outbound_created":False,"sent":False}


def _save_shared_fallback(conn,job,customer,result,original_reason,created,*,repository=None,adopt=False):
    import shared_business_evidence as SHARED
    if adopt and SHARED.adopt_domain(conn,customer,result,repository=repository):
        customer=_valid_customer(conn,job["customer_id"],repository=repository)
        result={**result,**SHARED.assess(conn,customer,result["sources"],repository=repository)}
    SHARED.record(conn,customer,result,repository=repository)
    return _finish_shared_intake(conn,job,customer,result,original_reason,created,repository=repository)


def _prepare_due(conn,current,*,repository=None):
    """Original startup normalization and backlog seed, before recovery strategies."""
    if repository is not None and repository.conn is not conn:raise ValueError("Intake research connection mismatch")
    stale=(current-dt.timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
    stamp=current.strftime("%Y-%m-%d %H:%M:%S")
    if repository:
        repository.recover_stale(MAX_ATTEMPTS,now_str(),stale)
        repository.normalize_due(stamp,now_str())
    else:
        # Startup recovery only for abandoned claims. Never retry immediately.
        stale=(current-dt.timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            """UPDATE crm_intake_research_jobs
               SET status=CASE WHEN attempts>=? THEN 'needs_human' ELSE 'retry' END,
                   due_at=?,last_error='worker_interrupted',updated_at=?
               WHERE status='running' AND updated_at<?""",
            (MAX_ATTEMPTS,now_str(),now_str(),stale)
        )
        # Normalize only FUTURE 6h/24h retries after the older 30min policy.
        # Never move an already-due retry to the current instant on each poll:
        # this would make due_at > captured 'current' and starve every cycle.
        stamp=current.strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            DB_ACCESS.sql_for(
                conn,
                sqlite="""UPDATE crm_intake_research_jobs SET due_at=?,updated_at=?
                   WHERE status='retry' AND due_at > ?
                     AND due_at >
                       (SELECT datetime(i.created_at,'+30 minutes')
                        FROM crm_customer_intake i WHERE i.id=intake_id)
                     AND (SELECT datetime(i.created_at,'+30 minutes')
                          FROM crm_customer_intake i WHERE i.id=intake_id)<=?""",
                pg="""UPDATE crm_intake_research_jobs SET due_at=%s,updated_at=%s
                   WHERE status='retry' AND due_at > %s
                     AND due_at >
                       (SELECT to_char(CAST(i.created_at AS timestamp) + interval '30 minutes','YYYY-MM-DD HH24:MI:SS')
                        FROM crm_customer_intake i WHERE i.id=intake_id)
                     AND (SELECT to_char(CAST(i.created_at AS timestamp) + interval '30 minutes','YYYY-MM-DD HH24:MI:SS')
                          FROM crm_customer_intake i WHERE i.id=intake_id)<=%s""",
            ),
            (stamp,now_str(),stamp,stamp)
        )
    return stamp,enqueue(conn,due_at=stamp,repository=repository)


def _select_due(conn,cutoff,*,repository=None):
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Intake research connection mismatch")
        return repository.select_due(cutoff)
    return conn.execute(
        """SELECT j.* FROM crm_intake_research_jobs j
           WHERE j.status IN ('pending','retry') AND j.due_at<=?
           ORDER BY
             CASE
               -- A genuine review draft with no country/local IANA zone
               -- is a live approval blocker. Finish its independent
               -- company-identity investigation before repeating old,
               -- repeatedly failed site lookups.
               WHEN EXISTS (
                   SELECT 1 FROM email_outbox e
                   JOIN customers c ON c.id=e.customer_id
                   WHERE e.customer_id=j.customer_id
                     AND e.status IN ('draft','awaiting_approval')
                     AND e.approved_at IS NULL
                     AND e.sent_at IS NULL
                     AND (trim(COALESCE(c.country,''))=''
                          OR trim(COALESCE(c.tz,''))='')
               ) THEN 0
               WHEN j.status='pending' THEN 1
               WHEN j.last_error='shared_business_recovery_v1' THEN 2
               ELSE 3
             END,
             j.due_at,j.created_at,j.id LIMIT 1""",
        (cutoff,)
        ).fetchone()


def _claim_due(conn,found,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake research connection mismatch")
    job=dict(found)
    customer=_valid_customer(conn,job["customer_id"],repository=repository)
    if not customer:
        if repository:repository.cancel_claim(job,now_str())
        else:conn.execute("""UPDATE crm_intake_research_jobs
            SET status='cancelled',last_error='hold_or_identity_changed',
                updated_at=? WHERE id=?""",(now_str(),job["id"]))
        return None
    stamp=now_str()
    if repository:repository.claim(job,stamp)
    else:conn.execute("""UPDATE crm_intake_research_jobs
        SET status='running',attempts=attempts+1,updated_at=?
        WHERE id=? AND status IN ('pending','retry')""",(stamp,job["id"]))
    job["attempts"]+=1
    if repository:
        job["updated_at"]=stamp
        job["customer_snapshot"]=customer
    return job


def _official_failure_reason(result):
    reason = (result.get("reason") or result.get("status") or "no_official_evidence")
    if result.get("errors"):
        evidence_errors=result["errors"]
        reason += ":"+str(evidence_errors[0])[:210]
        # Preserve the additional source-specific failure of the
        # sitemap strategy; no web content is ever counted as proof.
        if len(evidence_errors)>1:
            extra="; fallback_errors="+",".join(
                str(x.get("url") or "").split("/")[-1]+":"+
                str(x.get("error") or "")[:60]
                for x in evidence_errors[1:4]
                if isinstance(x,dict))
            reason+=extra[:175]
    return reason


def _persist_official_result(conn,job,customer,result,domain_resolution_history,*,current,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake research result connection mismatch")
    report=_summary_md(result,job_id=job["id"],
                       date=current.strftime("%Y-%m-%d %H:%M"))
    old=str(customer.get("profile_md") or "").strip()
    merged_profile = (old+"\n\n" if old else "")+report if REPORT_MARKER not in old else old
    if REPORT_MARKER not in old:
        if repository:repository.save_profile(job,customer,merged_profile,now_str())
        else:conn.execute("""UPDATE customers SET profile_md=?,updated_at=?
            WHERE id=? AND excluded=1 AND status='待背调' AND exclude_reason=?""",
            (merged_profile,now_str(),
             job["customer_id"],INTAKE.HOLD))
    # Auto-populate blank country/tz from freshly scraped official website & contact evidence
    if (not str(customer.get("country") or "").strip() or not str(customer.get("tz") or "").strip()) and not repository:
        try:
            import customer_timezone_inference as TZ_INFER
            import services as SV
            c_rows = [dict(r) for r in conn.execute(
                "SELECT email, phone FROM contacts WHERE customer_id=?", (job["customer_id"],)
            ).fetchall()]
            inferred = TZ_INFER.infer_customer_geo(
                {**customer, "profile_md": merged_profile},
                contacts=c_rows,
                allow_fallback=False,
            )
            if inferred and inferred.get("tz"):
                inferred_country = inferred.get("country") or None
                inferred_tz = inferred.get("tz") or None
                sets = []
                params = []
                if inferred_country:
                    sets.append("country=CASE WHEN trim(COALESCE(country,''))='' THEN ? ELSE country END")
                    params.append(inferred_country)
                if inferred_tz:
                    sets.append("tz=CASE WHEN trim(COALESCE(tz,''))='' THEN ? ELSE tz END")
                    params.append(inferred_tz)
                if sets:
                    sets.append("updated_at=?")
                    params.extend([now_str(), job["customer_id"]])
                    conn.execute(
                        "UPDATE customers SET " + ", ".join(sets) + " WHERE id=?",
                        tuple(params),
                    )
                    SV.log_change(
                        conn, "customers", job["customer_id"], "tz", None,
                        f"{inferred_country or ''}|{inferred_tz or ''}",
                        reason=f"官网研究自动推断客户国家与时区 ({inferred.get('source')})",
                        actor="lanjing_intake_research_worker",
                    )
        except Exception as geo_exc:
            import logging
            logging.getLogger(__name__).warning(
                "intake_research geo inference skipped for %s: %s: %s",
                job.get("customer_id"), type(geo_exc).__name__, geo_exc,
            )
    summary={
        "status":result.get("status"),
        "created_contacts":result.get("created_count",0),
        "imported_mailbox_source_recovered":result.get("official_source_recovered_count",0),
        "imported_mailbox_attempts":[{
            "site":attempt.get("site"),
            **attempt["mailbox_confirmation"],
        } for attempt in (result.get("attempts") or [])[:3]
          if attempt.get("mailbox_confirmation")],
        "official_evidence":len(result.get("official_evidence") or []),
        "official_findings":(result.get("official_findings") or [])[:3],
        "domain_resolution_attempts":domain_resolution_history,
        "research_only":True,"outbound_created":False,
    }
    if repository:repository.complete(job,_bounded_research_json(summary),now_str())
    else:conn.execute("""UPDATE crm_intake_research_jobs SET status='done',
        last_error=NULL,result_json=?,updated_at=? WHERE id=?""",
        (_bounded_research_json(summary),now_str(),job["id"]))
    if repository:repository.wake_trial(job["customer_id"],now_str())
    else:conn.execute("UPDATE crm_intake_trial_jobs SET next_attempt_at=? WHERE customer_id=? AND stage='category_evidence_waiting'",(now_str(),job["customer_id"]))
    return summary


def run_once(*, research_fn=None, current=None):
    if SCOPE.active_company() != "LANJING":
        return {"ok":True,"action":"wrong_company","outbound_created":False}
    explicit_current=current is not None
    current=current or _now()
    conn=get_conn()
    job=None
    created=0
    domain_resolution_history=[]
    try:
        stamp,created=_prepare_due(conn,current)
        recovered_country_conflicts=requeue_wrong_country_official_domains(conn)
        recovered_korean_local=requeue_korean_local_registry_strategy(conn)
        recovered_korean_card=requeue_korean_card_context_once(conn)
        recovered_inputs=requeue_corrected_intake_inputs(conn)
        recovered_card_country_hint=requeue_card_country_hint_once(conn)
        recovered_countryless=requeue_unresearched_country_once(conn)
        recovered_card_direct_site=requeue_card_direct_site_once(conn)
        recovered_card_fakeip_doh=requeue_card_fakeip_doh_once(conn)
        recovered_new_evidence=requeue_late_enrichment_evidence(conn)
        recovered_domains=requeue_alternate_domain_search(conn)
        recovered_localized_names=requeue_localized_weak_domain_candidate(conn)
        recovered_short_name=requeue_short_company_name_site_path_recovery(conn)
        recovered_country_tld=requeue_country_tld_prior_candidate_once(conn)
        recovered_korean_manufacturer=requeue_false_korean_trade_day_type_once(conn)
        recovered_periodic_domains=requeue_periodic_domain_refresh(conn,current=current)
        recovered_403=requeue_official_403_www_recovery(conn)
        recovered_sitemap=requeue_official_sitemap_recovery(conn)
        recovered_oversize=requeue_official_oversize_recovery(conn)
        recovered_semantic=requeue_official_semantic_extraction_recovery(conn)
        recovered_gateway=requeue_official_gateway_after_contact_gap(conn)
        recovered_exhausted_gateway=requeue_exhausted_official_gateway_discovery(conn)
        recovered_deep=requeue_official_deep_navigation_after_gateway_gap(conn)
        recovered_imported_mailbox=requeue_imported_mailbox_evidence(conn)
        recovered_imported_sitemap=requeue_imported_mailbox_sitemap_recovery(conn)
        recovered_locale_home=requeue_locale_footer_contact_gap(conn)
        recovered_rendered_home=requeue_rendered_locale_footer_gap(conn)
        recovered_fakeip_doh=requeue_fake_ip_render_recovery(conn)
        recovered_chromium_startup=requeue_browser_startup_timeout_recovery(conn)
        recovered_sector_catalogue=requeue_official_sector_evidence_gap(conn)
        recovered_invalid_json=requeue_invalid_research_json(conn)
        recovered_periodic=requeue_automatic_contact_refresh(conn,current=current)
        import shared_business_evidence as SHARED
        recovered_shared=SHARED.queue_intake(conn,limit=3,now=stamp)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        # A recovery may be stamped with now_str() a second after the
        # decision clock was captured. Do not report idle merely because
        # a newly requeued job falls outside that stale one-second cutoff.
        # Explicit test/replay clocks remain deterministic.
        cutoff=(current.strftime("%Y-%m-%d %H:%M:%S")
                if explicit_current else
                max(current.strftime("%Y-%m-%d %H:%M:%S"),now_str()))
        found = _select_due(conn,cutoff)
        if not found:
            conn.commit()
            return {"ok":True,"action":"idle","enqueued":created,
                    "recovered_country_conflicts":len(recovered_country_conflicts),
                    "recovered_korean_local":len(recovered_korean_local),
                    "recovered_korean_card":len(recovered_korean_card),
                    "recovered_inputs":len(recovered_inputs),
                    "recovered_card_country_hint":len(recovered_card_country_hint),
                    "recovered_countryless":len(recovered_countryless),
                    "recovered_card_direct_site":len(recovered_card_direct_site),
                    "recovered_card_fakeip_doh":len(recovered_card_fakeip_doh),
                    "recovered_new_evidence":len(recovered_new_evidence),
                    "recovered_domains":len(recovered_domains),
                    "recovered_localized_names":len(recovered_localized_names),
                    "recovered_short_name":len(recovered_short_name),
                    "recovered_country_tld":len(recovered_country_tld),
                    "recovered_korean_manufacturer":len(recovered_korean_manufacturer),
                    "recovered_periodic_domains":len(recovered_periodic_domains),
                    "recovered_403":len(recovered_403),
                    "recovered_sitemap":len(recovered_sitemap),
                    "recovered_oversize":len(recovered_oversize),
                    "recovered_semantic":len(recovered_semantic),
                    "recovered_gateway":len(recovered_gateway),
                    "recovered_exhausted_gateway":len(recovered_exhausted_gateway),
                    "recovered_deep":len(recovered_deep),
                    "recovered_periodic":len(recovered_periodic),
                    "recovered_imported_mailbox":len(recovered_imported_mailbox),
                    "recovered_imported_sitemap":len(recovered_imported_sitemap),
                    "recovered_locale_home":len(recovered_locale_home),
                    "recovered_rendered_home":len(recovered_rendered_home),
                    "recovered_fakeip_doh":len(recovered_fakeip_doh),
                    "recovered_chromium_startup":len(recovered_chromium_startup),
                    "recovered_sector_catalogue":len(recovered_sector_catalogue),
                    "recovered_invalid_json":len(recovered_invalid_json),
                    "outbound_created":False,"sent":False}
        job=_claim_due(conn,found)
        conn.commit()
        if job is None:
            return {"ok":True,"action":"cancelled","enqueued":created,
                    "outbound_created":False,"sent":False}

        # Name-card/Agent imports often have company+country but no website.
        # Discover an exact-match first-party domain BEFORE invoking the
        # domain-bound CRM contact crawler; no made-up addresses are accepted.
        intake_customer=_valid_customer(conn,job["customer_id"])
        shared_recovery=SHARED.enabled() and job.get("last_error")==SHARED.QUEUED
        if intake_customer and job.get("last_error")=="v3_intake_country_recheck":
            from lanjing_intake_dependency_recovery import recover_known_domain_country
            import services as SV
            # Old first-party category evidence remains valid. Only the missing
            # country is investigated; never overwrite the research payload.
            try:geo=recover_known_domain_country(conn,intake_customer)
            except Exception as exc:geo={"ok":False,"reason":"office_geo_research_error:"+type(exc).__name__}
            conn.execute("""UPDATE crm_intake_research_jobs SET status='done',last_error=?,updated_at=?
                WHERE id=? AND status='running'""",(None if geo["ok"] else geo["reason"],now_str(),job["id"]))
            SV.log_change(conn,"crm_intake_research_jobs",job["id"],"v3_intake_country_result","running",geo["reason"],reason="country-only research; existing original evidence retained",actor="lanjing_intake_research_worker")
            if geo["ok"]:
                conn.execute("UPDATE crm_intake_trial_jobs SET next_attempt_at=? WHERE customer_id=? AND stage='category_evidence_waiting'",(now_str(),job["customer_id"]))
            conn.commit()
            return {"ok":True,"action":"country_verified" if geo["ok"] else "country_evidence_wait","customer_id":job["customer_id"],"reason":geo["reason"],"outbound_created":False,"sent":False}
        if intake_customer and not intake_customer.get("domain"):
            import services as SV
            domain_started_at=now_str()
            SV.log_change(
                conn,"crm_intake_research_jobs",job["id"],
                "domain_resolution_started",None,domain_started_at,
                reason="记录本轮官网核验开始时间，用于识别研究执行期间到达的新来源证据",
                actor="lanjing_intake_research_worker")
            conn.commit()
            try:
                strategy=original_domain_strategy(job.get("last_error"))
                domain_result=resolve_missing_domain(conn,intake_customer,**({"strategy":strategy} if strategy else {}))
            except Exception as exc:
                domain_result={"ok":False,"reason":
                               "official_domain_provider_error:"+type(exc).__name__}
            domain_resolution_history=_persist_domain_resolution(
                conn,job["id"],domain_result)
            if not domain_result.get("ok") and shared_recovery:
                conn.commit()
                ext=SHARED.collect(conn,intake_customer,extra_urls=_shared_source_hints(conn,job["id"],job["customer_id"]))
                current_customer=_valid_customer(conn,job["customer_id"])
                if not current_customer:
                    conn.execute("UPDATE crm_intake_research_jobs SET status='cancelled',last_error='hold_changed_during_research',updated_at=? WHERE id=?",(now_str(),job["id"]))
                    conn.commit();return {"ok":True,"action":"cancelled","sent":False}
                return _save_shared_fallback(conn,job,current_customer,ext,"domain_unverified",created,adopt=True)
            if not domain_result.get("ok"):
                state=_mark_failure(
                    conn,job,str(domain_result.get("reason") or "domain_unverified"),
                    current=current)
                conn.commit()
                return {"ok":True,"action":state,
                        "customer_id":job["customer_id"],
                        "reason":domain_result.get("reason"),
                        "domain_resolution":domain_resolution_history[-1],
                        "outbound_created":False,"sent":False}
            conn.commit()

        # Reuse the audited official-site crawler / contact parser. Only this
        # precise intake hold is exempted from its exclusion-for-research check.
        result=CONTACT.research_customer_contacts(
            conn,job["customer_id"],research_fn=research_fn,
            allow_official_referral=True,allow_intake_hold=True,
            **({"shared_transport_recovery":True} if shared_recovery else {}),
            **original_official_options(job.get("last_error"))
        )
        if not result.get("ok") or not result.get("official_evidence"):
            reason=_official_failure_reason(result)
            if shared_recovery:
                conn.commit()
                current_customer=_valid_customer(conn,job["customer_id"])
                if not current_customer:
                    conn.execute("UPDATE crm_intake_research_jobs SET status='cancelled',last_error='hold_changed_during_research',updated_at=? WHERE id=?",(now_str(),job["id"]))
                    conn.commit();return {"ok":True,"action":"cancelled","sent":False}
                ext=SHARED.collect(conn,current_customer,extra_urls=_shared_source_hints(conn,job["id"],job["customer_id"]))
                current_customer=_valid_customer(conn,job["customer_id"])
                if not current_customer:
                    conn.execute("UPDATE crm_intake_research_jobs SET status='cancelled',last_error='hold_changed_during_research',updated_at=? WHERE id=?",(now_str(),job["id"]))
                    conn.commit();return {"ok":True,"action":"cancelled","sent":False}
                return _save_shared_fallback(conn,job,current_customer,ext,reason,created)
            if job.get("last_error")=="official_sector_catalogue_retry":
                prior=conn.execute("SELECT result_json FROM crm_intake_research_jobs WHERE id=?",(job["id"],)).fetchone()
                try:saved=json.loads(prior[0] or "{}")
                except (TypeError,ValueError):saved={}
                if saved.get("official_evidence") and saved.get("official_findings"):
                    conn.execute("UPDATE crm_intake_research_jobs SET status='done',last_error=?,updated_at=? WHERE id=? AND status='running'",("category_supplement_failed:"+reason[:300],now_str(),job["id"]))
                    conn.commit()
                    return {"ok":True,"action":"category_evidence_wait","customer_id":job["customer_id"],"reason":reason[:300],"outbound_created":False,"sent":False}
            state=_mark_failure(conn,job,reason,current=current)
            conn.commit()
            return {"ok":True,"action":state,"customer_id":job["customer_id"],
                    "enqueued":created,"sent":False,"outbound_created":False}

        customer = _valid_customer(conn,job["customer_id"])
        if not customer:
            conn.rollback()
            conn.execute("""UPDATE crm_intake_research_jobs SET status='cancelled',
                last_error='hold_changed_during_research',updated_at=? WHERE id=?""",
                (now_str(),job["id"]))
            conn.commit()
            return {"ok":True,"action":"cancelled","sent":False,"outbound_created":False}
        summary=_persist_official_result(conn,job,customer,result,domain_resolution_history,current=current)
        conn.commit()
        if shared_recovery:
            from lanjing_intake_dependency_recovery import business_evidence
            ready=business_evidence(conn,job["customer_id"])["ready"]
            if not ready:
                current_customer=_valid_customer(conn,job["customer_id"])
                if current_customer:
                    ext=SHARED.collect(conn,current_customer,extra_urls=_shared_source_hints(conn,job["id"],job["customer_id"]))
                    if _valid_customer(conn,job["customer_id"]):
                        SHARED.record(conn,current_customer,ext)
                        ready=business_evidence(conn,job["customer_id"])["ready"]
            SHARED.finish(conn,job,customer,ready=ready,reason="official_or_independent_ready" if ready else "business_category_evidence_incomplete",official=True)
            conn.commit()
        return {"ok":True,"action":"researched",
                "customer_id":job["customer_id"],"enqueued":created,
                "created_contacts":summary["created_contacts"],
                "official_evidence":summary["official_evidence"],
                "outbound_created":False,"sent":False}
    except Exception as exc:
        conn.rollback()
        if job:
            try:
                _mark_failure(conn,job,f"{type(exc).__name__}:{exc}",current=current)
                conn.commit()
            except Exception:
                conn.rollback()
        return {"ok":True,"action":"research_error",
                "error":f"{type(exc).__name__}: {exc}"[:250],
                "outbound_created":False,"sent":False}
    finally:
        conn.close()


def run_batch(*,limit=MAX_BATCH,research_fn=None,current=None):
    import release_drain as DRAIN
    results=[]
    for _ in range(max(1,min(int(limit),MAX_BATCH))):
        if DRAIN.bg_holding("crm"):
            break
        r=run_once(research_fn=research_fn,current=current)
        results.append(r)
        # A single missing-domain, 403, or temporary provider failure should
        # not starve dozens of other intake customers in this worker cycle.
        # run_once atomically requeues its own failed job before returning.
        if r.get("action") in ("idle","wrong_company","research_error"):
            break
    return {"ok":True,"version":VERSION,
            "researched":sum(x.get("action")=="researched" for x in results),
            "results":results,"outbound_created":False,"sent":False}
