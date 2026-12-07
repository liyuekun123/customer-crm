"""Turn evidenced official-site contacts into human-review Lanjing first touches.

Only email syntax + MX are automatically verified; no mailbox ownership is claimed.
The pre-existing research do-not-send flag is a temporary technical hold and is
cleared ONLY for the exact untouched, official-source candidate after positive MX,
policy/suppression checks and no explicit human opt-out. This worker cannot approve,
schedule, send, or use the retired Luoke mailbox.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import approval_budget_service as BUDGET
import agent_work_service as AWS
import email_ai_provider as AIP
import crm_contact_research_service as RESEARCH
import email_outbox_service as EOS
import emailcheck as EC
import lanjing_initial_outreach_service as FIRST
import lanjing_pool_research_service as POOL
import luoke_business_context as LBC
import services as SV
from db import IdGen,get_conn,now_str

VERSION="lanjing-official-contact-activation-v5-autonomous-research"
HOLD_NOTE=RESEARCH.PENDING_VERIFY_NOTE
SOURCE=RESEARCH.SOURCE_PREFIX+":"
VERIFICATION_BATCH=5
DRAFT_BATCH=5
# Provider is mandatory for customer-facing copy, never an optional quota.
# The orchestrator supplies a bounded per-cycle batch for worker resilience;
# there is no daily AI call quota.
_REAL_OPT_OUT=("do not contact","don't contact","unsubscribe","opt out",
               "停止联系","拒绝联系","退订","禁联")
# Independently verified saved business cards may support a *new* Lanjing
# first-touch proposal; historical Luoke sending rights never transfer.
_LEGACY_VERIFIED_PREFIXES=(
    "LUOKE_SAVED_CONTACT:", "LUOKE readonly historical contact:",
    "LUOKE_REPLIED_CONTACT:")




def _fit_for_first_touch(customer: dict, contact: dict | None = None,
                         conn=None) -> bool:
    rank=POOL._rank(customer)
    if rank<0:return False
    # Sector keywords and a relevant company name only route research;
    # neither is a commercial decision. Every cold retained first touch
    # requires a CURRENT, source-anchored Provider buyer verdict. Genuine
    # historical quote/sample relationships use a separate warm lane.
    if conn is None:return False
    from lanjing_retained_ai_fit_service import positive_review
    return positive_review(conn,customer["id"])


def _source_kind(contact: dict) -> str:
    source=str(contact.get("source") or "")
    if source.startswith(SOURCE):return "verified_official"
    if source.startswith("Customer Intake business card:"):
        return "claimed_card_personal_mailbox_mx_only"
    if source.startswith(_LEGACY_VERIFIED_PREFIXES):
        return "verified_legacy_card"
    if (source.startswith("External Agent API:")
            and contact.get("name")
            and contact.get("verify_result")=="通过"
            and contact.get("email_mx")==1
            and not contact.get("is_do_not_send")):
        # MX validates the company domain, not the contact’s employment.
        return "mx_verified_named_import_not_employment_proof"
    return "unaccepted"




def _source_valid(contact: dict, customer: dict) -> bool:
    source=str(contact.get("source") or "")
    kind=_source_kind(contact)
    if kind=="verified_official":
        return RESEARCH._official_source_for_domain(
            source[len(SOURCE):],customer.get("domain"))
    if kind!="verified_legacy_card":
        return False
    # Historical saved contact is usable only after Lanjing's own MX
    # check and exact parent/subdomain match. No consumer mailbox guessing.
    if (contact.get("verify_result")!="通过" or contact.get("email_mx")!=1
            or contact.get("is_do_not_send") or not contact.get("verified_at")):
        return False
    from urllib.parse import urlparse
    addr=str(contact.get("email") or "").strip().lower()
    site=str(customer.get("domain") or "").strip().lower()
    home=(urlparse(site if "://" in site else "https://"+site).hostname
          or "").removeprefix("www.")
    host=addr.rsplit("@",1)[-1] if FIRST._EMAIL.fullmatch(addr) else ""
    return bool(home and host and (host==home or host.endswith("."+home)))


def _customer_eligible(conn, contact: dict, customer: dict, legacy_id: str) -> bool:
    if (customer.get("status")!="待开发" or customer.get("excluded")
            or customer.get("merged_into") or not _fit_for_first_touch(customer,contact,conn)):
        return False
    if not _source_valid(contact,customer):return False
    if any(x in str(contact.get("notes") or "").casefold() for x in _REAL_OPT_OUT):
        return False
    if not legacy_id or not POOL._historical_research_allowed(legacy_id,conn=conn):
        return False
    try:
        # Use FIRST._facts's audited owner-release context, never the raw
        # SQL customer dict. Raw records misclassify legitimate owner-released
        # migration holds as permanent suppression.
        checked_customer,history=FIRST._facts(
                conn,customer["id"],contact.get("email") or "")
        from lanjing_historical_referral_intelligence import relationship_first_touch_block
        if relationship_first_touch_block(
                conn,checked_customer,history,contact.get("email") or ""):
            return False
        if FIRST._restriction_errors(
                checked_customer,history,contact.get("email") or ""):
            return False
        # Genuine quotation/sample requests belong to the warm continuity
        # lane. A neutral historical courtesy reply ("noted", etc.) is not
        # itself evidence of buying intent and must not strand the account.
        demand=any(
            e.get("evidence_kind")=="customer_reply"
            and e.get("direction") in ("in","inbound")
            and not POOL.AUTOMATED_REPLY.search(str(e.get("summary") or "")[:160])
            and (POOL.QUOTE_REQUEST.search(str(e.get("summary") or ""))
                 or POOL.SAMPLE_REQUEST.search(str(e.get("summary") or "")))
            for e in history.get("evidence",[]))
        if demand or POOL._historical_priority(customer)[
                "buyer_request_evidence_count"]>0:
            return False
    except Exception:
        return False
    if conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? LIMIT 1",
                    (customer["id"],)).fetchone():return False
    if conn.execute("SELECT 1 FROM whatsapp_outbox WHERE customer_id=? LIMIT 1",
                    (customer["id"],)).fetchone():return False
    if conn.execute(
        "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' "
        "AND task_type NOT IN ('lanjing_pool_research',"
        "'lanjing_existing_product_application_research') LIMIT 1",
        (customer["id"],)).fetchone():return False
    if conn.execute(
        """SELECT 1 FROM contacts ct JOIN customers c ON c.id=ct.customer_id
           WHERE lower(trim(ct.email))=lower(trim(?))
             AND ct.customer_id<>? AND COALESCE(c.merged_into,'')=''
           LIMIT 1""",(contact.get("email"),customer["id"])
    ).fetchone():return False
    return True


def _rows(conn, *, unverified: bool, limit: int) -> list[tuple]:
    # Read and choose bounded source-matched candidates; all mutations
    # compare the contact's current status again under SQLite's write lock.
    status_clause=("ct.verify_result='待核验' AND ct.is_do_not_send IN (0,1) AND ct.verify_note=?"
                   if unverified else
                   "ct.verify_result='通过' AND ct.email_mx=1 AND "
                   "ct.verified_at IS NOT NULL AND ct.is_do_not_send=0")
    allowed_sources=("ct.source LIKE 'Agent官网研究:%'" if unverified else
        "(ct.source LIKE 'Agent官网研究:%' OR "
        "ct.source LIKE 'LUOKE_SAVED_CONTACT:%' OR "
        "ct.source LIKE 'LUOKE readonly historical contact:%' OR "
        "ct.source LIKE 'LUOKE_REPLIED_CONTACT:%')")
    rows=conn.execute(
        """SELECT ct.*,cu.name customer_name,cu.domain customer_domain,
                  cu.customer_type customer_type,cu.status customer_status,
                  cu.country customer_country,cu.tz customer_tz,
                  cu.excluded customer_excluded,cu.merged_into customer_merged_into,
                  l.legacy_customer_id legacy_id
           FROM contacts ct
           JOIN customers cu ON cu.id=ct.customer_id
           JOIN lanjing_history_links l ON l.lanjing_customer_id=cu.id
           WHERE """+status_clause+"""
             AND ct.email IS NOT NULL AND trim(ct.email)<>''
             AND """+allowed_sources+"""
             AND cu.status='待开发' AND cu.excluded=0
             AND COALESCE(cu.merged_into,'')=''
           ORDER BY CASE WHEN lower(cu.customer_type) LIKE '%masterbatch%'
                  OR cu.customer_type LIKE '%母粒%' THEN 0 ELSE 1 END,
                    cu.id, CASE WHEN ct.role_class='采购' THEN 0 WHEN ct.role_class='R&D' THEN 1 ELSE 2 END, ct.is_primary DESC, ct.id
           """,(HOLD_NOTE,) if unverified else ())
    out=[]
    selected_customers=set()
    for r in rows:
        contact=dict(r)
        if contact['customer_id'] in selected_customers:continue
        customer=dict(conn.execute("SELECT * FROM customers WHERE id=?",
                                   (contact["customer_id"],)).fetchone())
        if _customer_eligible(conn,contact,customer,contact["legacy_id"]):
            out.append((contact,customer))
            selected_customers.add(contact['customer_id'])
            if len(out)>=limit:break
    return out


def preview_backfill(conn, *, limit=150) -> dict:
    """Read-only funnel for prioritizing CRM-owned preflight and research.

    Counting verified MX contacts alone is misleading: a relevant buyer fit,
    accepted source and inherited suppression must still pass. The preview
    uses the exact _rows gate for actual candidates, and never initiates
    AI, site research, contact verification or real customer mutations.
    """
    from collections import Counter
    from lanjing_retained_ai_fit_service import (
        positive_review, _official_pages, _evidence_hash,
    )
    source_rows=conn.execute(
        """SELECT DISTINCT c.id FROM customers c JOIN contacts ct
             ON ct.customer_id=c.id
            WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
              AND c.status='待开发' AND ct.verify_result='通过'
              AND ct.email_mx=1 AND ct.verified_at IS NOT NULL
              AND ct.is_do_not_send=0
              AND NOT EXISTS(SELECT 1 FROM email_outbox e
                              WHERE e.customer_id=c.id)
              AND NOT EXISTS(SELECT 1 FROM tasks t
                              WHERE t.customer_id=c.id AND t.status='open'
                                AND t.task_type='first_touch')
            ORDER BY c.id LIMIT ?""",(max(1,min(int(limit),500)),)).fetchall()
    # Bootstrap/synthetic databases can lack the optional legacy link table.
    # No established owner/history -> no qualified first touch.
    from database_access import table_exists
    has_links=table_exists(conn,"lanjing_history_links")
    eligible_pairs=(
        _rows(conn,unverified=False,limit=max(1,min(int(limit),500)))
        if source_rows and has_links else set())
    eligible_ids={customer["id"] for _,customer in eligible_pairs}
    copy_ready=0
    copy_cached=0
    copy_deferred=0
    if eligible_pairs:
        import provider_efficiency_guard as EFFICIENCY
        import provider_skill_retrieval as SKILLS
        from lanjing_historical_referral_intelligence import provider_history_pack
        from lanjing_retained_ai_fit_service import grounded_evidence
        revision=SKILLS.source_revision(AIP.LBC.SKILL_PATHS)
        model=AIP.current_model()
        stored=table_exists(conn,"provider_copy_yield")
        for contact,company in eligible_pairs:
            try:
                checked,history=FIRST._facts(
                    conn,company["id"],contact["email"])
                historical=provider_history_pack(
                    history,company_domain=checked.get("domain") or "")
                trusted=grounded_evidence(conn,company["id"])
                digest=EFFICIENCY.evidence_digest(
                    company,contact,{**historical,
                                     "grounded_official_fit_refs":trusted},
                    prompt_version=VERSION,model=model,
                    skill_source_revision=revision)
                row=(conn.execute("""SELECT evidence_hash,last_outcome,
                      reason,rejected_count,last_attempt_at,next_retry_at FROM provider_copy_yield
                      WHERE customer_id=? AND task_name=?""",
                      (company["id"],"generate_initial_outreach_v1")).fetchone()
                     if stored else None)
                if not EFFICIENCY.attempt_allowed_for_row(row,digest):
                    if (row and row["last_outcome"] in EFFICIENCY.BLOCKED_STATES):
                        copy_cached+=1
                    else:
                        copy_deferred+=1
                    continue
                copy_ready+=1
            except Exception:
                # Never claim readiness when the source guard cannot be
                # computed. The specialist worker owns retries/errors.
                copy_deferred+=1
    reasons=Counter()
    for source in source_rows:
        cid=source["id"]
        if cid in eligible_ids:
            reasons["eligible_for_worker_preflight"]+=1
            continue
        company=dict(conn.execute("SELECT * FROM customers WHERE id=?",
                                  (cid,)).fetchone())
        cards=conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND "
            "verify_result='通过' AND email_mx=1 AND "
            "verified_at IS NOT NULL AND is_do_not_send=0",
            (cid,)).fetchall()
        if not any(_source_valid(dict(ct),company) for ct in cards):
            reasons["unaccepted_or_unmatched_contact_source"]+=1
            continue
        link=(conn.execute(
            "SELECT 1 FROM lanjing_history_links WHERE lanjing_customer_id=?",
            (cid,)).fetchone() if has_links else None)
        if not link:
            reasons["no_historical_link"]+=1
            continue
        if not positive_review(conn,cid):
            prior=conn.execute(
                "SELECT evidence_hash,decision,provider_status FROM "
                "lanjing_retained_ai_fit_audit WHERE customer_id=?",
                (cid,)).fetchone() if table_exists(conn,"lanjing_retained_ai_fit_audit") else None
            pages=_official_pages(conn,company)
            if not prior:
                key="no_buyer_fit_review"
            elif prior["evidence_hash"]!=_evidence_hash(company,pages):
                key="changed_evidence_requires_fit_review"
            elif prior["provider_status"] in ("failed","ungrounded"):
                key="fit_evidence_unverified"
            else:
                key="grounded_nonbuyer_or_uncertain"
            reasons[key]+=1
            continue
        # Exact _customer_eligible includes cross-company aliases, prior
        # correspondence, opt-outs and historical buyer referrals. Do NOT
        # bypass those for counts or for autonomous work.
        reasons["existing_relation_or_contact_policy_block"]+=1
    return {"ok":True,"read_only":True,
            "raw_verified_gateways":len(source_rows),
            "eligible_for_worker_preflight":len(eligible_ids),
            "draftable_after_rejection_cache":copy_ready,
            "identical_copy_rejections_cached":copy_cached,
            "copy_preflight_deferred":copy_deferred,
            "reasons":dict(reasons),
            "requires_fit_review":(
                reasons["no_buyer_fit_review"]+
                reasons["changed_evidence_requires_fit_review"]),
            "provider_calls":0,"sent":False}


def verify_batch(*, limit: int=VERIFICATION_BATCH) -> dict:
    conn=get_conn()
    out=[]
    try:
        FIRST._scope(conn)
        for contact,customer in _rows(conn,unverified=True,limit=max(1,min(limit,VERIFICATION_BATCH))):
            cid=contact["id"]
            # A human can set a hard opt-out independently of the temporary
            # research holding flag; never downgrade that decision.
            human_opt_out=conn.execute(
                """SELECT 1 FROM change_log
                   WHERE entity='contacts' AND entity_id=?
                     AND field='is_do_not_send'
                     AND actor NOT IN ('lanjing_research_verifier','lanjing_contact_dnd_reclass_v1','system','agent')
                   LIMIT 1""",(cid,)
            ).fetchone()
            if human_opt_out:continue
            result=EC.check(contact["email"],check_mx=True)
            outcome=str(result.get("result") or "待核验")
            mx=result.get("mx_status")
            if mx=="error":continue   # transient resolver failure, retry later
            if mx=="none":outcome="无MX"
            if outcome not in ("通过","无MX","语法非法"):continue
            # Only the machine-staged 'awaiting verification' note can be
            # cleared; this is not an opt-out override.
            conn.execute("BEGIN IMMEDIATE")
            current=conn.execute(
                "SELECT * FROM contacts WHERE id=?",(cid,)
            ).fetchone()
            if not current or current["verify_result"]!="待核验" or current["is_do_not_send"] not in (0,1):
                conn.rollback()
                continue
            if str(current["verify_note"] or "") != HOLD_NOTE:
                conn.rollback()
                continue
            now=now_str()
            ready=(outcome=="通过" and mx=="ok")
            changed=conn.execute(
                """UPDATE contacts SET verify_result=?,email_mx=?,verified_at=?,
                       verify_note=?,is_do_not_send=?
                   WHERE id=? AND verify_result='待核验' AND is_do_not_send IN (0,1)
                     AND verify_note=?""",
                (outcome,1 if ready else 0,now,
                 ("官网来源 + 独立 MX 通过；仅解除研究暂挂，仍须人工批准邮件"
                  if ready else "邮箱 MX 不可达，禁止开发"),
                 0 if ready else 1,cid,HOLD_NOTE)
            ).rowcount
            if changed!=1:
                conn.rollback();continue
            SV.log_change(conn,"contacts",cid,"verify_result","待核验",outcome,
                reason="官网邮件来源核对及独立域名 MX 检测；不发送",actor="lanjing_research_verifier")
            if int(contact.get("is_do_not_send") or 0)!=(0 if ready else 1):
                SV.log_change(conn,"contacts",cid,"is_do_not_send",
                    int(contact.get("is_do_not_send") or 0),0 if ready else 1,
                    reason=("独立 MX 核验通过；新来源不等于营销授权" if ready
                            else "独立 MX 核验失败：收件域名无 MX 或邮箱格式非法"),
                    actor="lanjing_research_verifier")
            conn.commit()
            out.append({"contact_id":cid,"customer_id":customer["id"],
                        "verified":ready,"result":outcome})
        return {"ok":True,"checked":len(out),"items":out,"sent":False,
                "approved":False}
    finally:conn.close()



_UNSAFE_COLD_COPY=re.compile(
    r"\b(?:Luoke|as (?:we|I) (?:discussed|quoted)|your (?:order|purchase|"
    r"requirement|current supplier)|we (?:manufacture|produce)|our factory|"
    r"equivalent to|drop.in replacement|guaranteed delivery)\b",
    re.I)
_UNSUPPORTED_PRODUCT_CODE=re.compile(
    r"\b(?:AO|UV|HALS|FR)[- ]?\d{2,4}(?:[A-Z])?\b",re.I)

_FAMILY_NAMES={
    "抗氧剂":"antioxidants",
    "Antioxidant":"antioxidants",
    "紫外线吸收剂":"UV absorbers",
    "受阻胺光稳定剂":"HALS light stabilizers",
    "阻燃剂":"flame retardants",
}


def _intro_product_families(available):
    """Only advertise families present in the currently sellable catalog."""
    known={_FAMILY_NAMES[str(item.get("category") or "")]
           for item in (available or [])
           if str(item.get("category") or "") in _FAMILY_NAMES}
    return [name for name in ("antioxidants","UV absorbers",
                             "HALS light stabilizers","flame retardants")
            if name in known]


_HARD_RISK_CUES=re.compile(
    r"do.not.contact|unsubscribe|opt.out|禁联|禁发|退订|拒绝联系|"
    r"fabricat|hallucinat|falsely.claim|invented|捏造|虚构|伪造|"
    r"冒充|错误地声称|错误采购|已采购.*无证据|未经证实.*已采购|"
    r"manufactur|our.factory|冒充工厂|未经授权|wrong.company|"
    r"unsupported.outreach.claim|unapproved.grade",
    re.I)
_SOFT_RISK_CUES=re.compile(
    r"缺少.{0,100}(?:一手|需求|采购|应用|来源|证据|联系人)|"
    r"(?:未提供|未知|缺乏|不明确).{0,70}(?:采购负责人|具体需求|采购需求|联系人|采购证据)|"
    r"(?:不足以|无法证实|无法确认).{0,95}(?:采购|需求|应用|针对性|客户)|"
    r"unconfirmed.buyer|insufficient.(?:buyer|purchas|need|demand|evidence)|"
    r"lack.of.(?:purchas|buyer|specific.needs|first.hand)",
    re.I)


def _risk_review(flags):
    """Provider self-report is advisory; G01–G08 independently verify facts."""
    return [],[str(f)[:240] for f in (flags or [])[:10] if str(f or "").strip()]


def _wrong_employee_sender_in_ai_body(body: str, sender: dict | None,
                                      customer: dict) -> bool:
    """Check actual CRM sender identity, not a blanket ban on Alex's name."""
    expected=(
        str(sender.get("sender_email") or "").strip().lower()
        if sender else
        "alex@lanjingchemical.com" if customer.get("owner_user_id")=="usr_alex"
        else ""
    )
    if not expected:
        return False  # The canonical downstream sender gate remains mandatory.
    known=(
        ("alex@lanjingchemical.com",
         r"\bAlex\s+Li\b|alex@lanjingchemical\.com"),
        ("iris@lanjingchemical.com",
         r"\bIris\s+Sun\b|iris@lanjingchemical\.com"),
    )
    return any(
        email!=expected and re.search(pattern,str(body or ""),re.I)
        for email,pattern in known
    )


def _intake_sellable_offer_hints(conn, customer, catalog,*,repository=None):
    """Intake product is a tentative supplier topic, NEVER evidence of buyer usage."""
    if not callable(getattr(conn, "execute", None)):
        return []
    try:
        rows=repository.intake_offer_rows(customer["id"]) if repository is not None else conn.execute(
            """SELECT products_json FROM crm_customer_intake
               WHERE customer_id=? AND source IN ('external_agent','manual_quick')
                 AND status IN ('created_hold','existing')
               ORDER BY created_at DESC LIMIT 5""",
            (customer["id"],)).fetchall()
    except Exception:
        if repository is not None:raise
        return []
    result=[]
    seen=set()
    for row in rows:
        try: codes=json.loads(row["products_json"] or "[]")
        except (ValueError,TypeError):continue
        if not isinstance(codes,list):continue
        for raw in codes:
            # Existing numeric grades (AO-168, HALS-770) and standalone
            # catalogue codes (DBDPE, APP, PCTP, BDP, etc.) are both valid
            # seller hints. A hint is NEVER buyer procurement evidence.
            token=str(raw or "").strip().upper()
            match=re.match(
                r"^\s*(?:(?:ANTIOXIDANT|ANTIOXIDANTS|UV ABSORBER|STABILIZER)"
                r"[\s:/-]+)?([A-Z][A-Z0-9]*-\d+[A-Z0-9-]*)\b",
                token)
            if match:
                code=match.group(1)
            else:
                # Accept only a complete exact SKU, optionally followed by
                # one parenthesized description. Do not mine arbitrary prose
                # or infer a grade from a buyer's narrative.
                match=re.fullmatch(
                    r"([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)"
                    r"(?:\s+\([^()]{1,100}\))?",token)
                code=match.group(1) if match else ""
            if code not in catalog or code in seen:continue
            seen.add(code)
            result.append({
                "code":code,"category":catalog[code].get("category"),
                "basis":"owner_intake_supplier_offer_hint_not_customer_purchase",
                "buyer_purchase_confirmed":False,
                "source":"crm_customer_intake",
            })
            if len(result)>=5:return result
    return result


def _exhibition_card_business_hints(conn,customer,*,repository=None):
    """Curate owner-supplied handwritten company context, not buyer facts.

    The raw imported transcript mixes contact details, operational metadata,
    older correspondence and unverifiable buying statements. Pass only brief
    explicitly labeled company/product notes to the writer as internal topic
    hints; never translate them into present-day buyer claims.
    """
    if not callable(getattr(conn,"execute",None)):
        return []
    try:
        rows=repository.card_business_notes(customer["id"]) if repository else conn.execute(
            """SELECT notes FROM crm_customer_intake
               WHERE customer_id=? AND status='created_hold'
               ORDER BY created_at DESC LIMIT 5""",
            (customer["id"],)).fetchall()
    except Exception:
        return []
    hints=[]
    for row in rows:
        raw=str(row["notes"] or "")
        if "EXHIBITION-ARCHIVE-ID:" not in raw:
            continue
        # Never read the administrative "candidate contact" import fields
        # as business/product evidence.
        archive=raw.split("EXHIBITION-ARCHIVE-ID:",1)[-1]
        for line in archive.splitlines():
            match=re.match(
                r"^\s*(?:[-*]\s*)?"
                r"(名片旁备注|历史感兴趣产品|公司备注|企业备注|业务备注|"
                r"主营业务|主营产品|产品类型)\s*[：:]\s*(.{2,200})\s*$",
                line)
            if not match:
                continue
            kind,value=match.groups()
            value=re.sub(r"\b[^\s@<>]+@[^\s@<>]+\.[a-zA-Z]{2,}\b",
                         "[contact removed]",value)
            value=re.sub(r"(?<!\w)(?:\+?\d[\d ()-]{8,}\d)",
                         "[phone removed]",value).strip()
            if not value or value in {".","-","无","未记录"}:
                continue
            hint={"kind":kind,"text":value[:160],
                  "source":"original_exhibition_card_note",
                  "current_purchase_confirmed":False}
            if hint not in hints:
                hints.append(hint)
            if len(hints)>=6:
                return hints
    return hints


def _technical_supplier_hypothesis_offers(conn, customer, catalog,*,repository=None):
    """Seller-side hypothesis independently rebuilt from first-party evidence."""
    if not callable(getattr(conn, "execute", None)):
        return []
    try:
        import lanjing_intake_progress_service as PROGRESS
        snapshot=PROGRESS.project(conn,customer["id"],**({"repository":repository.trial_progress} if repository is not None else {}))
    except Exception:
        return []
    out=[]
    for item in ((snapshot or {}).get("technical_application_opportunities") or [])[:2]:
        if not isinstance(item,dict):
            continue
        code=str(item.get("product_code") or "").upper()
        if (code not in catalog or
                item.get("status")!="industry_application_hypothesis"
                or item.get("buyer_usage_confirmed") is not False
                or item.get("specific_grade_confirmed") is not False):
            continue
        out.append({
            "code":code,"category":catalog[code].get("category"),
            "basis":"verified_manufacturing_industry_hypothesis_not_purchase",
            "buyer_purchase_confirmed":False,
            "source":"official_product_chain_industry_hypothesis",
            "verification_question":str(item.get("verification_question") or "")[:180],
        })
    return out


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("verified_first_touch_copy")
def prepare_copy_context(conn,customer,contact,*,historical,warm_context,parallel_recipient=False,trial_inquiry_mode=False,rejection_info=None,repository=None):
    """Shared original COPY strategy with explicitly scoped database reads."""
    if repository is not None and repository.conn is not conn:
        raise PermissionError("Unsupported COPY strategy repository or trial lane")
    # An old internal product match is not proof of a buyer's demand.
    # Without documented quotation/sample continuity, introduce only broad
    # currently sellable families; do not invite invented grade claims.
    intro_only=not any(
        str(x.get("basis") or "")=="documented_quote_or_sample"
        for x in (warm_context.get("product_matches") or []))
    confirmed_products=([] if intro_only
                        else warm_context.get("allowed_products") or [])
    allowed_codes={str(p.get("code") or "").upper() for p in confirmed_products}
    # An identifiable director, owner or business contact can answer about
    # the category or redirect voluntarily. Generic switchboard mailboxes
    # alone should receive referral-led copy.
    from contact_identity_policy import load_customer_contacts, recipient_context
    customer_contacts=load_customer_contacts(conn,customer.get("id"),repository=repository)
    identity_context=recipient_context(
        contact,customer_contacts=customer_contacts,company_name=customer.get("name"))
    gateway=not bool(identity_context.get("direct_to_person"))
    company_policy=LBC.provider_context(conn,technical=False,**({"repository":repository} if repository is not None else {}))
    # A product visible in the seller's catalog plus a documented website
    # application match is a permitted *offer*, NOT evidence of buyer demand.
    # Never let a generic company classification authorize a specific grade.
    catalog={(str(x.get("code") or "").upper()):x for x in
             ((company_policy.get("product_policy") or {}).get(
                  "sellable_product_catalog") or [])}
    # Deterministic first-party evidence confidence, NOT AI self-confidence.
    # A matched resin/catalogue keyword alone never authorizes an exact SKU.
    import first_touch_grade_confidence as GRADE_CONF
    grade_decisions=[]
    if trial_inquiry_mode and callable(getattr(conn,"execute",None)):
        try:
            grade_decisions=GRADE_CONF.evaluate(
                conn,customer["id"],customer.get("domain"),
                warm_context.get("application_fit_products") or [],**({"repository":repository} if repository is not None else {}))
        except Exception as exc:
            # Missing/stale research is NOT permission to name specific SKUs.
            # Retain a family-level introduction and diagnostic evidence.
            if rejection_info is not None:
                rejection_info["grade_evidence_error"]=type(exc).__name__
    recipient_grade_verified=GRADE_CONF.verified_recipient_for_grades(
        contact.get("role_class"),contact.get("role"))
    technically_qualified=GRADE_CONF.allowed_codes(grade_decisions)
    # A verified sales/export mailbox is a valid gateway, but is NOT a buyer.
    # It receives a family-level introduction and a procurement referral CTA.
    # A contact's job title controls routing, not tentative product offers.
    grade_allowed=technically_qualified if trial_inquiry_mode else None
    category_only_families=sorted({
        x["family"] for x in grade_decisions
        if not x["allowed"] or not recipient_grade_verified})
    application_options=[]
    for x in (warm_context.get("application_fit_products") or []):
        if not isinstance(x,dict):continue
        code=str(x.get("code") or "").upper()
        if not code or code not in catalog or code in allowed_codes:continue
        if grade_allowed is not None and code not in grade_allowed:continue
        if x.get("basis")!="application_fit_not_customer_purchase":continue
        # A website keyword classified "weak" must not be promoted to an
        # exact-grade AI offer even if a caller bypasses the evidence brief.
        if str(x.get("match_type") or "").casefold() not in ("strong","medium"):
            continue
        import first_touch_evidence_brief as GRADE_FIT
        if not GRADE_FIT._grade_supported_for_terms(
                code,x.get("application_terms") or []):
            continue
        if not any(str(e.get("url") or "")==str(x.get("source_url") or "")
                   for e in (warm_context.get("evidence") or [])
                   if isinstance(e,dict) and e.get("source")=="official first-party CRM research"):
            continue
        if any(str(y.get("code") or "").upper()==code for y in application_options):
            continue
        application_options.append({
            "code":code,"category":catalog[code].get("category"),
            "application_terms":list(x.get("application_terms") or [])[:5],
            "match_type":x["match_type"],
            "basis":"seller_offer_option_for_official_application_not_purchase",
            "source_url":x["source_url"]})
    # Two grades are enough for an introductory option; prefer complementary
    # antioxidant roles in polyolefin applications over database row order.
    if trial_inquiry_mode:
        import first_touch_evidence_brief as COPY_BRIEF
        application_options=COPY_BRIEF.select_intro_offer_options(
            application_options,warm_context.get("official_application_terms") or [])
    preselected_offers=_intake_sellable_offer_hints(conn,customer,catalog,**({"repository":repository} if repository is not None else {}))
    import first_touch_catalog_supply_offers as PORTFOLIO
    portfolio_offers=(PORTFOLIO.provider_options(conn,customer["id"],catalog,**({"repository":repository} if repository is not None else {}))
                      if trial_inquiry_mode and callable(getattr(conn,"execute",None))
                      else [])
    technical_hypothesis_offers=(
        _technical_supplier_hypothesis_offers(conn,customer,catalog,**({"repository":repository} if repository is not None else {}))
        if trial_inquiry_mode and not (
            warm_context.get("business_scope") or {}).get("target_unit")
        else [])
    offerable_products=[]
    for option in (preselected_offers+portfolio_offers+confirmed_products+
                   application_options+technical_hypothesis_offers):
        if str(option.get("code") or "").upper() not in {
                str(x.get("code") or "").upper() for x in offerable_products}:
            offerable_products.append(option)
    # The evidence-led list is a recommendation priority, NOT the full set
    # of genuine Lanjing SKUs. Never reject a real catalogue grade merely
    # because automatic research returned zero exact-grade candidates.
    priority_codes={str(x.get("code") or "").upper() for x in offerable_products}
    live_catalog_index=LBC._product_index(
        (company_policy.get("product_policy") or {}).get(
            "sellable_product_catalog") or [])
    allowed_codes=set(live_catalog_index)
    # The AI must be told the exact verified employee sender BEFORE copy
    # generation, and the same immutable snapshot must reach the draft guard.
    # Resolving it after the Provider returns caused Iris drafts to fail with
    # personal_ai_sender_snapshot_stale (or contain Alex's personal greeting).
    import multi_sales_email_policy as PERSONAL_SENDER
    try:
        sender=(
            PERSONAL_SENDER.ai_sender_context(conn,customer["id"],**({"repository":repository.identity_store} if repository is not None else {}))
            if callable(getattr(conn,"execute",None)) else None)
    except Exception as exc:
        if rejection_info is not None:
            rejection_info["sender_error"]=type(exc).__name__
        return None
    binding=({k:sender[k] for k in
              ("user_id","mailbox_account_id","signature_hash")}
             if sender else None)
    if rejection_info is not None and binding:
        rejection_info["sender_binding"]=binding
    families=_intro_product_families(
        (company_policy.get("product_policy") or {}).get(
            "sellable_product_catalog") or [])
    writer_identity=PERSONAL_SENDER.writer_identity(sender)
    # A human B2B email needs a commercial goal before technical detail.
    # Style is advisory; all independent evidence/contact/send hard gates stay.
    import first_touch_commercial_writing as COMMERCIAL
    commercial_brief=COMMERCIAL.brief(
        contact,recipient_grade_verified=recipient_grade_verified,
        allowed_products=offerable_products,
        category_only_families=category_only_families,
        identity_context=identity_context)
    # A newly verified PERSON at a previously contacted company has not
    # personally received the old generic email. Give the model the actual
    # prior Lanjing outbound routing facts, not the old unsent generic draft
    # nor a false statement that this person was already contacted.
    prior_company_outbound=[]
    if parallel_recipient:
        try:
            prior_company_outbound=[{
                "recipient":str(item["to_addr"] or "")[:160],
                "subject":str(item["subject"] or "")[:160],
                "sent_at":str(item["sent_at"] or "")[:30],
                "new_named_recipient_previously_received_this":False,
            } for item in (repository.prior_company_outbound(customer["id"],str(contact.get("email") or "").strip().lower()) if repository is not None else conn.execute(
                """SELECT to_addr,subject,sent_at FROM email_outbox
                   WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
                     AND sent_at IS NOT NULL AND lower(trim(to_addr))<>?
                   ORDER BY sent_at DESC LIMIT 5""",
                (customer["id"],str(contact.get("email") or "").strip().lower())
            ).fetchall())]
        except Exception:
            if repository is not None:raise
            prior_company_outbound=[]
    context={
        **writer_identity,
        "customer_id":customer["id"],
        "crm_customer_reference":{
            "profile_md":str(customer.get("profile_md") or ""),
            "notes":str(customer.get("notes") or ""),
            "usage":"Historical CRM reference; verify freshness and target-company scope before using facts.",
        },
        "luoke_business_context":company_policy,
        "operating_product_families":families,
        "business_relation_state":("new_named_recipient_existing_company_outbound"
                                   if parallel_recipient else "not_contacted"),
        "prior_company_outbound_to_other_recipients":prior_company_outbound,
        "prospect":{
            "company_name":customer.get("name"),
            "country":customer.get("country"),
            "domain":customer.get("domain"),
            "company_type":customer.get("customer_type"),
        },
        "contact":{
            "name":contact.get("name"),"role_class":contact.get("role_class"),
            "role":contact.get("role"),
            "email":contact.get("email"),
            "identity_and_greeting":identity_context,
            "source_kind":_source_kind(contact),
        },
        "strategy":{
            "channel":"email","gateway_mode":gateway,
            "intro_product_categories_only":bool(intro_only and not offerable_products),
            "grade_offer_policy_version":(
                GRADE_CONF.VERSION if trial_inquiry_mode else None),
            "objective":(
                "Continue Alex Li's evidenced personal relationship with the "
                "contact while explicitly introducing independent Lanjing. "
                "Ground any commercial follow-up in documented history only."
                if warm_context.get("personal_continuity") else
                "Introduce Qingdao Lanjing as a supplier. Address "
                + (str(identity_context.get("target_person_name") or "").strip() or "this named recipient")
                + " directly by name (do not use '<Company> Team' or generic "
                "forwarding-request wording). Prefer a concrete product/application "
                "connection and ask whether relevant preselected seller grades "
                "could be useful; their presence in intake notes is NOT proof "
                "of buyer usage or current demand."
                if preselected_offers and identity_context.get("direct_to_person") else
                "Introduce independent Qingdao Lanjing Chemical as a "
                "China-based additive sourcing supplier. Address "
                + str(identity_context.get("target_person_name") or "").strip()
                + " directly by name without '<Company> Team' or generic "
                "gatekeeper referral phrasing. Choose a grounded commercial "
                "benefit and an appropriate simple next step."
                if identity_context.get("direct_to_person") else
                "Introduce independent Qingdao Lanjing Chemical as a "
                "China-based additive sourcing supplier. Choose a grounded "
                "commercial benefit and an appropriate simple next step."),
        },
        "personal_continuity":warm_context.get("personal_continuity") or {},
        "full_historical_relationship":historical,
        "allowed_products":offerable_products,
        "preselected_supplier_offer_hints":preselected_offers,
        "technical_application_hypothesis_offers":technical_hypothesis_offers,
        "application_fit_options":application_options,
        "grade_evidence_decisions":grade_decisions,
        "category_only_families":category_only_families,
        "commercial_writing_brief":commercial_brief,
        "recipient_grade_role_verified":recipient_grade_verified,
        "recipient_route":("direct_buyer_or_technical" if recipient_grade_verified
                           else "direct_named_contact" if identity_context.get("direct_to_person")
                           else "procurement_referral_gateway"),
        "official_application_terms":warm_context.get("official_application_terms") or [],
        "research_evidence_quality":warm_context.get("official_evidence_quality") or "unclassified",
        "product_matches":warm_context.get("product_matches") or [],
        "evidence":warm_context.get("evidence") or [
            {"type":"customer_company_classification",
             "value":str(customer.get("customer_type") or "")[:120]}],
        "constraints":[
            ("Compose this message in the voice of the VERIFIED OWNER employee "
             +sender["sender_display_name"]+" <"+sender["sender_email"]+
             ">, not a DIFFERENT colleague. Never substitute a coworker. "
             "The final signature "
             "will be attached by CRM from the owner's mailbox."
             if sender else
             "Use the already configured Lanjing sender for this customer. "
             "For legacy Alex-owned records the sender is Alex Li "
             "<alex@lanjingchemical.com>; do not substitute a colleague. "
             "The CRM attaches the authorized signature separately."),
            "For sequential recipient rotation, another company recipient may have been contacted; never claim this recipient saw it or imply prior direct contact with this person.",
            "Recipient research must prefer evidenced procurement or sourcing "
            "people, then suitable named technical/management people. Only "
            "when no usable relevant contact exists may a generic company "
            "mailbox be used for referral; info@ is lower priority than a "
            "suitable named person, and generic sales@ is LOWER priority "
            "than info@. Do not call a sales inbox a purchasing contact. "
            "Never guess job titles or personal email addresses.",
            "Research the official business before writing. Customer product "
            "facts must be grounded, but customer purchasing and compound "
            "formulations remain unknown until confirmed. This factual "
            "boundary belongs in INTERNAL reasoning, not repeated in the email.",
            "An actual sellable grade from allowed_products may be introduced "
            "tentatively, including preselected supplier offer hints and small "
            "owner-intake + independently checked company-category catalogue examples. "
            "This NEVER proves the buyer uses or buys that grade, or that "
            "its formulation has been technically validated. Do not promise "
            "supply for a grade absent from the sellable catalog.",
            "Technical application hypotheses are seller-side possibilities, "
            "not buyer usage, formulation or current purchase evidence. "
            "Ask which stabilization system matters rather than claiming "
            "this company uses AO-264/BHT.",
            "Do not invent purchases, stock, factory ownership, pricing, "
            "certifications, regulatory compliance or guaranteed performance. "
            "Do not assert that the buyer already uses the proposed additive.",
            "Read real correspondence before selecting the role/CTA; respect "
            "any already-given referral and all contact restrictions.",
            "Write to the recipient, not to a CRM reviewer. Follow "
            "commercial_writing_brief as advisory suggestions; choose the goal from current evidence and correspondence; "
            "do not dump research notes, internal uncertainty or gate results "
            "into the customer-facing email.",
            "Draft only. Human approval and sending remain controlled by CRM.",
        ],
    }
    if trial_inquiry_mode:
        # Separate material policy/context from the previously rejected cold
        # copy. This changes the CENTRAL digest legitimately, without erasing
        # a rejected record or retrying an identical provider prompt.
        context["strategy"].update({
            "copy_strategy_revision":"official_inquiry_v8_purpose_first_referral_advisory",
            "first_contact_mode":(
                "named_business_contact_unconfirmed_buyer_role"
                if contact.get("name") else "official_business_mailbox"),
            "current_crm_workflow":{
                "customer_status":customer.get("status"),
                # These callers prepare *draft only* while a new-intake
                # technical hold is still in place. Passing a raw
                # customer_excluded=true here caused the model to classify
                # the hold as a DNC refusal even AFTER the CRM had independently
                # checked the hard gates. Never change the actual DB flag here.
                "new_intake_technical_hold":bool(
                    customer.get("excluded") and
                    customer.get("source_primary")=="Customer Intake" and
                    customer.get("status")=="待背调"),
                "release_condition":"Only after this draft passes independent "
                    "hard policy checks may CRM remove the exact new-intake "
                    "technical hold in the same transaction. Sending still "
                    "requires the owner's separate human approval.",
                "draft_only":True,
                "source_of_truth":"actual hard-gate checks before and after copy",
            },
            "objective":(
                "Use the buyer's actual business and confirmed category clues "
                "to identify a commercially worthwhile opening. Let the "
                "recipient see WHY this particular Lanjing product or supply "
                "option might be useful, then choose a natural, low-effort "
                "business next step. Speak as a tactful export SALES person, "
                "not as a company-information analyst. Do not mechanically "
                "follow a fixed fact→catalogue→relevance-question sequence "
                "or put research uncertainty and technical disclaimers into "
                "the email. The unified provider_writing_policy determines "
                "voice and sentence structure."
            ),
        })
        if contact.get("name"):
            context["strategy"]["recipient_priority"]="named_person_before_general_info"
            context["constraints"].extend([
                "Address this actual named contact by the supplied name, "
                "as a respectful first introduction. Do NOT claim the person "
                "still works there, owns purchasing, knows Lanjing, or has "
                "previously requested products without reliable correspondence.",
                "Company info@ is a low-priority referral fallback and "
                "company sales@ is an even lower-priority LAST resort. "
                "Before using either, search for actual relevant named "
                "procurement, R&D, technical, management or other suitable "
                "contacts with evidence; never invent a title or mailbox. "
                "Offer a normal B2B "
                "supplier conversation rather than a generic switchboard "
                "forwarding request; ask to be redirected only if appropriate.",
            ])
        if warm_context.get("exhibition_business_note_context"):
            # The recipient was published by the company's actual website,
            # while user-supplied exhibition notes identify plausible supply
            # categories. No specific buyer grade or procurement role is
            # required merely to PREPARE a reviewed introduction.
            context["crm_customer_reference"]={
                "profile_md":"","notes":"",
                "usage":"Only selected card-business hints are used as "
                        "tentative product/category targeting context.",
            }
            context["strategy"].update({
                "copy_strategy_revision":"exhibition_company_notes_official_inbox_v1",
                "first_contact_mode":"company_card_notes_official_mailbox",
                "card_business_hints":_exhibition_card_business_hints(
                    conn,customer,**({"repository":repository} if repository is not None else {})),
                "objective":(
                    f"Write a concise genuine supplier introduction addressed directly "
                    f"to {identity_context['target_person_name']} by name (even if the "
                    f"published inbox is a company/shared mailbox; do not use '<Company> Team' "
                    f"or generic forwarding-request phrasing). Choose suitable ADDITIVE SUPPLY "
                    f"examples from Lanjing's active catalogue informed by the owner's "
                    f"company/product notes. Do not claim any current order, use or purchase."
                    if identity_context.get("direct_to_person") else
                    "Write a concise genuine supplier introduction "
                    "to the company's published email address. Choose "
                    "suitable ADDITIVE SUPPLY examples from Lanjing's active "
                    "catalogue informed by the owner's company/product "
                    "notes. Do not claim any current order, use or purchase. "
                    "Offer a low-friction conversation or appropriate "
                    "purchasing-team referral."),
            })
            context["constraints"].append(
                "The user supplied historic card/company annotations as "
                "sales background. Never mention a past exhibition, prior "
                "meeting, historical interest, or alleged existing buyer "
                "demand in the external email.")
        if warm_context.get("card_first_touch_without_official_site"):
            # Use only compact owner-authored business/product hints, not the
            # raw imported archive with older names, volumes or alleged POs.
            # The hints are tentative commercial angles, not evidence that a
            # prospect presently buys a product or attended an exhibition.
            context["crm_customer_reference"]={
                "profile_md":"",
                "notes":"",
                "usage":"Original archive withheld; concise owner-supplied "
                        "company/product hints are in strategy.card_business_hints.",
            }
            context["prospect"]["company_type"]=None
            context["strategy"].update({
                "copy_strategy_revision":"business_card_owner_notes_v4_tentative_supply",
                "first_contact_mode":"named_card_first_without_verified_website",
                "objective":(
                    (f"Write a natural short first supplier introduction addressed directly to "
                     f"{identity_context['target_person_name']} by name (do not use '<Company> Team' "
                     f"or generic 'please forward to purchasing' gatekeeper phrasing). "
                     if identity_context.get("direct_to_person") else
                     "Write a natural short first supplier introduction. ") +
                    "Use owner-supplied card business/product hints to CHOOSE a "
                    "relevant seller offer from Lanjing's active catalogue; "
                    "they are NOT proven current purchases, formulations or "
                    "prior enquiries. If a lightweight official company "
                    "observation is available, use it without requiring a "
                    "perfect website verification. Ask one easy question "
                    "without referring to an old event or prior meeting."),
                "card_contact_evidence":warm_context.get("card_contact_evidence"),
                "card_business_hints":_exhibition_card_business_hints(
                    conn,customer,**({"repository":repository} if repository is not None else {})),
            })
            context["constraints"].extend([
                "Owner-supplied exhibition-card company and product notes are "
                "valid INTERNAL sales context for targeting an introductory "
                "offer. Do not state that the customer currently uses, buys, "
                "requests or has previously discussed those products.",
                "The source is a user/Agent-submitted business-card CLAIM. "
                "MX only checked the address domain, NOT mailbox ownership "
                "or the recipient's current employment or business title.",
                "Do not include any declarative claim of customer demand: "
                "NEVER write 'you need', 'you buy', 'you use', 'your company "
                "imports', 'your current purchases' or 'you requested'. "
                "Introduce ONLY our independent supply capability. Use "
                "a buyer-neutral CTA such as 'Would discussing AO-168 supply "
                "options be relevant to your team?' without presuming use, "
                "purchase history, an import volume, or a current enquiry.",
                "The prospect's website was NOT independently established. "
                "Never claim to have reviewed its website, confirmed its "
                "compounding products, imports, AO-168 use, buying history "
                "or historic volume. Do not mention the old physical card, "
                "a prior event, or an alleged previous discussion.",
                "Do not invent Korean registered names or addresses. "
                "Present a tentative sourcing introduction, never a quotation "
                "or an assumption that this person is purchasing manager.",
            ])
        if portfolio_offers:
            context["strategy"].update({
                "catalogue_supply_examples_version":PORTFOLIO.VERSION,
                "catalogue_supply_examples":[
                    (x["public_grade"]+" (BP-12)" if x["public_grade"]=="UV-531"
                     else x["public_grade"]) for x in portfolio_offers],
                "objective":"Preserve natural commercial copy. If customer business matches "
                    "a supplier category but buyer exact usage is unknown, name "
                    "2-3 ACTUAL available Lanjing portfolio grades as Lanjing "
                    "SUPPLY examples (not their established purchase), e.g. "
                    "'We supply UV-531 (BP-12), HALS-944 and HALS-622'. "
                    "No technical performance guarantee, fit certification, or "
                    "claim that the buyer currently uses these grades. "
                    "Ask if UV absorbers or HALS are relevant to their purchasing.",
            })
        context["constraints"].extend([
            "Customer website observations are context, not evidence of "
            "their purchasing. Confirm facts from official primary sources "
            "when useful; the saved CRM keywords are not mandatory wording.",
            "Internal intake holds and approval restrictions belong to CRM. "
            "Do NOT mention workflow, confidence scores, missing research, "
            "unverified contact roles, or a list of technical conditions "
            "in the customer-facing email.",
            "Prefer verified customer products and relevant prescreened "
            "supplier offers over generic category templates. Human-selected "
            "grade hints are NOT proof of customer usage or present demand. "
            "Do not default to antioxidants when stronger HALS/UV evidence exists.",
            "Unknown demand is normal on first contact. Return a usable "
            "commercial introduction unless an actual opt-out or factual "
            "safety problem is evidenced. Approval remains with the owner.",
        ])
    if trial_inquiry_mode and warm_context.get("inplace_quality_redraft") is True:
        # Owner-authorized quality re-test replaces an unsent draft IN PLACE.
        # Strong model confidence cannot substitute missing resin/product/
        # end-use evidence. The original buyer role is only a sales gateway.
        context["strategy"].update({
            "copy_strategy_revision":"inplace_family_fallback_v2",
            "first_contact_mode":"fresh_initial_supplier_introduction_not_followup",
            "objective":(
                "Rewrite this UNSENT initial email as a normal business "
                "introduction. Lead with the actual customer product; give "
                "one credible additive-family supply reason; ask the sales "
                "or export recipient to forward this email to raw-material "
                "purchasing or PVC formulation, or share the correct email "
                "address. Mention sunlight exposure only if useful as a "
                "conditional application. Do not add a sentence about "
                "needing formulation reviews or service-condition checks."
            ),
        })
        context["constraints"].append(
            "The earlier draft was never delivered. Do not say 'following up' "
            "and do not include an unauthorized grade or prior contact claim.")
    if trial_inquiry_mode and warm_context.get("inplace_natural_rewrite") is True:
        # Owner asks for SECOND revision of an unapproved, never-sent review.
        # Unlike the earlier technical-grade recovery, the task is now a
        # natural sales introduction that facilitates purchasing referral.
        context["strategy"].update({
            "copy_strategy_revision":"owner_requested_natural_intro_v6_autonomous_web",
            "first_contact_mode":"first_contact_unsent_review_rewrite",
            "objective":(
                "Use the company's official product information to find a "
                "real commercial connection. Write as a knowledgeable "
                "polymer-additives export salesperson: make a focused supplier "
                "offer relevant to their business and invite an easy, useful "
                "response. A named business person can reply directly; a "
                "purchasing or technical referral is a fallback, NOT a "
                "mandatory scripted ask. Treat sunlight exposure as a "
                "possible application only if relevant, without layering "
                "defensive qualifiers. No invented exact buyer usage, "
                "performance guarantees or prior correspondence."
            )
        })
        context["constraints"].append(
            "This is a new first email, not an actual follow-up: the earlier "
            "review was NEVER sent. Do not inherit its excessively cautious "
            "body. Human approval and a separate send action are still needed.")
    if trial_inquiry_mode and warm_context.get(
            "grade_fit_redraft_after_bad_weak_match") is True:
        # This is a new owner-requested, independently gated AI review draft.
        # A previous unsent draft wrongly promoted 'plastics'/'masterbatch'
        # to specialty grade authority. Prompt changes materially, but the
        # normal employee, DNC, official-domain and review gates still hold.
        context["strategy"].update({
            "copy_strategy_revision":"owner_requested_grade_fit_redraft_v1",
            "first_contact_mode":"fresh_initial_supplier_introduction_not_a_reply",
            "objective":(
                "This is a new first contact replacing an unsent draft, "
                "not a follow-up. Ignore that draft's unsupported exact "
                "grade. Select a truthful additive family from the current "
                "supplier offering and use commercial_writing_brief to write "
                "a short, normal supplier introduction and easy recipient-"
                "appropriate request. No need to explain why a specific "
                "grade is unavailable; that is an internal CRM decision."
            ),
        })
        context["constraints"].append(
            "A previous unsent draft is not correspondence. Avoid invented "
            "history, disallowed grades or unverified customer demand.")
    if trial_inquiry_mode and warm_context.get(
            "business_scope_quality_redraft") is True:
        # Real unit-specific business evidence is a different dimension from
        # the chemical SKU match. A parent's vertical cannot prove a specific
        # subsidiary makes the same products. Intake hints are conditional.
        scope=warm_context.get("business_scope") or {}
        context["business_scope"]=scope
        if scope.get("target_unit"):
            # Parent navigation/catalogue snippets were not attributed to the
            # particular unit. Do not feed them back as verified applications.
            context["evidence"]=[]
            context["official_application_terms"]=[]
            context["product_matches"]=[]
        context["strategy"].update({
            "copy_strategy_revision":"business_scope_quality_redraft_v3_parent_evidence_filtered",
            "objective":(
                "Write a fluent supplier introduction for the EXACT target "
                "business unit, not another division of its parent group. "
                "Use a relevant product family and a plausible customer "
                "application as a conditional business connection where "
                "needed. Use commercial_writing_brief for role-appropriate "
                "detail and the simple purchasing/technical referral. "
                "Do not fabricate manufacturing operations or purchases."
            ),
        })
        context["constraints"].extend([
            "The target is "+str(scope.get("target_account") or "")+
            "; targeted business unit: "+str(scope.get("target_unit") or "unspecified")+
            ". Parent-group products from other divisions are not proof "
            "of this customer's activities.",
            "Possible but unverified application examples: "+
            ", ".join(scope.get("conditional_application_examples") or [])+
            ". Use these only as natural potential applications, not "
            "verified products or existing purchase requirements.",
            "The prior draft was never sent; a new human review is required."
        ])
    if trial_inquiry_mode and warm_context.get(
            "preflight_redraft_after_verified_no_smtp") is True:
        # Materially changed Provider input: no original email actually
        # reached this buyer, so it remains a fresh first contact.
        context["strategy"]["copy_strategy_revision"]=(
            "first_touch_fresh_provider_after_verified_no_smtp_v1")
        context["strategy"]["first_contact_mode"]=(
            "fresh_initial_supplier_introduction_not_a_reply")
        context["constraints"].extend([
            "The prior draft was stopped before SMTP and never reached the "
            "buyer. Write a NEW first introduction, not Re: or D7 follow-up. "
            "Do not mention prior approvals, scheduling, internal failures "
            "or claim an existing buyer relationship.",
            "Use saved official first-party company evidence for a concise "
            "fresh supplier offer with one purchasing referral question. "
            "The new output MUST require a new independent human approval.",
        ])
    if callable(getattr(conn,"execute",None)):
        import shared_business_evidence as SHARED
        if SHARED.enabled():
            context["independent_business_evidence"]=SHARED.context(conn,customer,**({"repository":repository.shared} if repository is not None else {}))
            context["constraints"].append("Independent company profile evidence is separate from official website, buying intent, recipient identity and mailbox evidence. Use only verified original operations as category context; do not claim a current purchase, exact grade use, or that we viewed their official website.")
    # Internal advisory: compare independently sourced buyer signals BEFORE
    # choosing a product. This is not a SKU approval gate, nor a purchase claim.
    import buyer_product_decision_service as BUYER_DECISION
    product_decision=BUYER_DECISION.decide(
        conn,customer,offerable_products,
        official_evidence=context.get("evidence"),
        application_fit_options=context.get("application_fit_options"),
        preselected=preselected_offers,stage="first_touch",**({"repository":repository} if repository is not None else {}))
    context["buyer_product_decision"]=product_decision
    context["constraints"].append(
        "Before drafting, compare buyer_product_decision.primary_product with "
        "the alternatives and stronger unmet opportunities. Explain INTERNALLY "
        "why the chosen product fits the company's evidence now and why competing "
        "products are not first. Prefer verified purchase history to vague sector "
        "matching, but do not treat old imports as current demand. An opportunity "
        "outside the current LIVE Lanjing sellable catalogue cannot be offered. "
        "An empty allowed_products shortlist is not a product ban. The decision "
        "is advisory: newer independently cited primary-source findings or an "
        "actual buyer request may justify a different authorized product. "
        "Record the actual rationale in draft_strategy/personalization_basis; "
        "never paste scores or reasoning into customer-facing mail.")
    return context, sender, binding, catalog, intro_only, offerable_products, preselected_offers, portfolio_offers, application_options, technical_hypothesis_offers, grade_decisions, recipient_grade_verified, category_only_families, allowed_codes, priority_codes, product_decision, gateway


_CURRENT_COPY_MODEL=object()

def copy_context_digest(conn,customer,contact,historical,prepared,*,repository=None,model=_CURRENT_COPY_MODEL):
    import provider_efficiency_guard as EFFICIENCY
    import provider_skill_retrieval as SKILL_SOURCES
    guard_active=callable(getattr(conn,"execute",None))
    (context, sender, binding, catalog, intro_only, offerable_products, preselected_offers, portfolio_offers, application_options, technical_hypothesis_offers, grade_decisions, recipient_grade_verified, category_only_families, allowed_codes, priority_codes, product_decision, gateway)=prepared
    return EFFICIENCY.evidence_digest(
        {**customer,"updated_at":None},{**contact,"verified_at":None},{
            "history":historical,
            "allowed_products":offerable_products,
            "preselected_supplier_offer_hints":preselected_offers,
            "supplier_catalog_portfolio_examples":portfolio_offers,
            "official_application_terms":context.get("official_application_terms") or [],
            "official_evidence":context.get("evidence") or [],
            "independent_business_evidence":context.get("independent_business_evidence"),
            "product_matches":context.get("product_matches") or [],
            "buyer_product_decision":product_decision,
            "personal_continuity":context.get("personal_continuity"),
            "gateway":gateway,"strategy":context.get("strategy"),
            "sender_binding":binding,
        },prompt_version=VERSION,model=AIP.current_model() if model is _CURRENT_COPY_MODEL else model,
        seller_catalogue_revision=(EFFICIENCY.seller_catalogue_revision(conn,**({"repository":repository} if repository is not None else {}))
                                   if guard_active else None),
        skill_source_revision=SKILL_SOURCES.source_revision(
            AIP.LBC.SKILL_PATHS))


def review_copy_proposal(conn,customer,contact,proposal,prepared,*,historical,warm_context,trial_inquiry_mode=False,rejection_info=None,copy_digest=None,record_yield=True,repository=None,yield_repository=None):
    """Original COPY post-Provider review; caller may own the yield transaction."""
    (context, sender, binding, catalog, intro_only, offerable_products, preselected_offers, portfolio_offers, application_options, technical_hypothesis_offers, grade_decisions, recipient_grade_verified, category_only_families, allowed_codes, priority_codes, product_decision, gateway)=prepared
    company_policy=context["luoke_business_context"]
    commercial_brief=context["commercial_writing_brief"]
    import buyer_product_decision_service as BUYER_DECISION
    import first_touch_commercial_writing as COMMERCIAL
    import first_touch_grade_confidence as GRADE_CONF
    import first_touch_catalog_supply_offers as PORTFOLIO
    import provider_efficiency_guard as EFFICIENCY
    shared_task="generate_initial_outreach_v1:central_copy_gate"
    guard_active=record_yield and callable(getattr(conn,"execute",None))
    subject=str(proposal.get("suggested_subject") or "").strip()
    model_subject=subject
    import first_touch_subject_policy as SUBJECT
    subject,rewritten=SUBJECT.supplier_subject(
        subject,evidence=context.get("evidence"))
    if rejection_info is not None:
        rejection_info["subject_editorial_advisories"]=(
            SUBJECT.subject_quality_advisories(subject))
    if rewritten and rejection_info is not None:
        rejection_info["subject_review"]="misleading_buyer_voice_corrected"
        rejection_info["provider_subject_original"]=model_subject[:165]
    body=str(proposal.get("suggested_body") or "").strip()
    if (not warm_context.get("personal_continuity")
            and _wrong_employee_sender_in_ai_body(body,sender,customer)):
        if rejection_info is not None:
            rejection_info["reasons"]=["wrong_employee_sender_in_ai_body"]
        return None,None,"provider_copy_rejected"
    # Provider prompts are not a sufficient safeguard: a fluent reply may
    # STILL ignore a completed old referral. Refuse to queue such copy.
    referral_known=(historical.get("explicit_customer_referral") or {}
                    ).get("known",False)
    repeats_referral=bool(re.search(
        r"(?:connect|introduce|refer|point\s+me\s+to|put\s+me\s+in\s+touch)"
        r".{0,130}(?:purchas|procure|sourc|responsible|right\s+person|colleague)"
        r"|(?:who|which\s+colleague).{0,85}(?:handles|responsible)"
        r".{0,75}(?:purchas|procure|sourc)",
        body,re.I|re.S))
    violations=[]
    if (trial_inquiry_mode and warm_context.get(
            "business_scope_quality_redraft") is True):
        import first_touch_business_quality as BUSINESS_COPY
        if rejection_info is not None:
            rejection_info["business_scope_style_advisories"]=(
                BUSINESS_COPY.quality_errors(
                    subject,body,warm_context.get("business_scope") or {}))
        # These are style/relevance suggestions, not a reason to reject
        # a truthful email with a different natural English sentence.
    if not isinstance(proposal,dict):violations.append("invalid_provider_result")
    # The owner retired mandatory referral boilerplate on 2026-11-11.
    # A named technical/commercial person can receive a respectful direct
    # first introduction even before their exact purchasing role is
    # confirmed. Keep referral as optional writing guidance, not an
    # independent approval blocker. Product claims, DNC, supplier identity
    # and grade authorization remain hard requirements.
    # Model self-rated confidence is not an independent fact check.
    # Never stall a truthful supplier introduction for a low subjective
    # number: the separate source, SKU and contact gates own that risk.
    if rejection_info is not None:
        try:
            reported=float(proposal.get("confidence"))
            if reported<0.75:
                rejection_info["provider_low_self_confidence_advisory"]=reported
        except (TypeError,ValueError):
            pass
    if referral_known and repeats_referral and rejection_info is not None:
        rejection_info.setdefault("semantic_advisories",[]).append(
            "possible_repeated_procurement_referral")
    hard_risks,soft_risks=_risk_review(proposal.get("risk_flags"))
    if hard_risks:
        violations.append("provider_hard_risk_flags")
        if rejection_info is not None:
            rejection_info["provider_hard_risks"]=[
                str(x)[:150] for x in hard_risks[:4]]
    if rejection_info is not None and soft_risks:
        rejection_info["advisory_risk_flags"]=soft_risks[:5]
    import first_touch_focus_policy as FOCUS
    # '紫外线吸收剂' is a product FAMILY, not a precise grade code.
    # Whitelist only independently authorized families or exact SKUs.
    # The separate body/subject grade detector remains mandatory.
    # Task shortlist is NON-EXCLUSIVE; only the actual seller catalogue
    # can disallow a grade. Category-only and newly useful real SKUs are
    # legitimate supplier statements even without buyer SKU evidence.
    invalid_focus=FOCUS.rejected_focus_entries(
        proposal.get("focus_products") or [],
        authorized_codes=set(catalog),
        authorized_families=category_only_families)
    if invalid_focus:
        violations.append("unapproved_focus_grade")
    # Numeric-grade regex alone misses UV-P, 3988 and 6PPD. Scan the
    # sellable catalogue and known specialty spellings so a Provider
    # cannot hide an unauthorized SKU in the BODY with focus_products=[].
    copy_text=subject+" "+body
    mentioned_codes=set(_UNSUPPORTED_PRODUCT_CODE.findall(copy_text))
    extra_codes=(set(catalog)|{"UV-P","3988","6PPD"})
    mentioned_codes.update(code for code in extra_codes
        if (len(code)>=3 and
            (any(ch.isdigit() for ch in code) or "-" in code or
             code in {"BDP","DBDPE","HPCTP","MCA","APP"}) and
            re.search(r"(?<![A-Za-z0-9])"+re.escape(code)+
                      r"(?![A-Za-z0-9])",copy_text,re.I)))
    if any(str(code).upper() not in allowed_codes
           for code in mentioned_codes):
        violations.append("unknown_product_not_in_lanjing_catalogue")
    # Keep only minimal transport sanity bounds, not a writing template.
    if not subject or len(subject)>998:violations.append("invalid_subject_transport")
    if not body or len(body)>20000:violations.append("invalid_body_transport")
    if (not warm_context.get("personal_continuity")
            and _UNSAFE_COLD_COPY.search(subject+" "+body)
            and rejection_info is not None):
        rejection_info.setdefault("semantic_advisories",[]).append(
            "possible_unsupported_historical_claim")
    # No lexical buyer-demand gate. Distinguishing actual purchase claims
    # from natural inquiries requires contextual evidence, not keywords.
    # The AI factual review can advise human approvers; independently
    # verifiable SKU, false company identity and DNC controls remain.
    # Owner removed the mandatory CRM-application-keyword gate (2026-11-11).
    # The writer can choose a better evidenced angle after its own research;
    # stale extracted terms must not force the body back into an old profile.
    violations.extend("business_integrity:"+str(e)[:75]
                      for e in LBC.validate_customer_facing_text(
                          subject+"\n"+body,
                          task_allowed_products=offerable_products,
                          sellable_products=(company_policy.get(
                              "product_policy") or {}).get(
                                  "sellable_product_catalog") or [],
                          allow_verified_personal_transition=bool(
                              warm_context.get("personal_continuity"))))
    if (not warm_context.get("personal_continuity") and
            re.search(r"\bLuoke\b|洛可化工",subject+"\n"+body,re.I)):
        # Historical CRM access does not prove a personal relationship.
        # The model may not claim a prior-employer association in a
        # genuine Lanjing cold first-touch without verified continuity.
        violations.append("unverified_legacy_brand_relationship")
    violations.extend("copy_policy:"+str(e)[:75]
                      for e in FIRST.copy_errors(subject,body))
    if violations:
        if rejection_info is not None:
            rejection_info["reasons"]=violations[:12]
        if guard_active:
            EFFICIENCY.mark(conn,customer["id"],copy_digest,
                "provider_copy_rejected",reason=",".join(violations[:9]),
                task_name=shared_task,repository=yield_repository)
        return None,None,"provider_copy_rejected"
    # Actual provider output may correctly supersede a tie in the
    # pre-model ranking. Freeze the true drafted product and a clearly
    # attributed (not yet independently verified) source explanation.
    # Freeze the actual drafted SELLER code even when it was absent from
    # the advisory prescreened shortlist. Otherwise the UI misleadingly
    # reports "no specific grade" for a real catalogue product the model
    # legitimately introduced.
    audit_products=list(offerable_products)
    seen_audit={str(x.get("code") or "").upper() for x in audit_products}
    try:
        live=LBC.allowed_products(conn,repository=repository) if repository is not None else LBC.allowed_products(conn) if guard_active else list(catalog.values())
        code_index=LBC._product_index(live)
        mentioned={
            code_index[public] for public in
            LBC.product_mentions(subject+" "+body) if public in code_index}
        for x in live:
            code=str(x.get("code") or "").upper()
            if code in mentioned and code not in seen_audit:
                audit_products.append(x)
                seen_audit.add(code)
        normalized=dict(proposal)
        normalized["focus_products"]=[
            code_index.get(str(code or "").strip().upper().replace(" ","-"),
                           str(code or "").strip().upper())
            for code in proposal.get("focus_products") or []]
    except Exception:
        audit_products=list(offerable_products)
        normalized=proposal
    final_product_decision=BUYER_DECISION.reconcile_model_choice(
        product_decision,normalized,subject=subject,body=body,
        allowed_products=audit_products)
    # Style observations aid subsequent human review, but are NOT extra
    # barriers that permanently stall otherwise safe first-touch drafts.
    if rejection_info is not None:
        rejection_info["commercial_writing_review"]={
            "version":COMMERCIAL.VERSION,
            "recipient_role":commercial_brief["recipient_role"],
            "single_commercial_goal":commercial_brief["single_commercial_goal"],
            "advisories":COMMERCIAL.quality_advisories(
                subject,body,role=commercial_brief["recipient_role"])
        }
    if rejection_info is not None:
        rejection_info["provider_research"] = proposal.get("research")
        rejection_info["provider_audit"] = proposal.get("_provider_audit")
        rejection_info["buyer_product_decision"] = final_product_decision
        rejection_info["buyer_product_provider_strategy"] = str(
            proposal.get("draft_strategy") or "")[:700]
        rejection_info["grounded_copy_evidence"]={
            "official_application_terms":context.get("official_application_terms") or [],
            "seller_offer_candidates":[x["code"] for x in
                preselected_offers+portfolio_offers+application_options+technical_hypothesis_offers],
            "supplier_catalog_portfolio_policy":(PORTFOLIO.VERSION
                if portfolio_offers else None),
            "supplier_catalog_portfolio_codes":[x["public_grade"]
                for x in portfolio_offers],
            "preselected_offer_policy":"owner_intake_tentative_supplier_offer_v1",
            "preselected_offer_codes":[x["code"] for x in preselected_offers],
            "technical_hypothesis_offer_codes":[
                x["code"] for x in technical_hypothesis_offers],
            "source_quality":context.get("research_evidence_quality"),
            "quality_gate":"business_integrity_without_application_keyword_gate",
            "buyer_purchase_confirmed":False,
            "evidence_confidence_policy":(
                GRADE_CONF.VERSION if trial_inquiry_mode else None),
            "minimum_grade_confidence":(
                GRADE_CONF.MIN_GRADE_CONFIDENCE if trial_inquiry_mode else None),
            "grade_decisions":grade_decisions[:12],
            "offered_grade_codes":[x["code"] for x in
                preselected_offers+portfolio_offers+application_options+technical_hypothesis_offers],
            "recipient_grade_role_verified":recipient_grade_verified,
            "recipient_route":("named_direct_commercial"
                if contact.get("name") else "company_gateway_referral"),
            "category_only_families":category_only_families,
            "business_scope_quality_revision":(
                "business_scope_quality_redraft_v2"
                if warm_context.get("business_scope_quality_redraft")
                else None),
        }
    if guard_active:
        EFFICIENCY.mark(conn,customer["id"],copy_digest,
            "accepted",reason="copy_gate_passed_pending_crm_approval_checks",
            task_name=shared_task,repository=yield_repository)
    return subject,body,"ai_provider"


def _ai_first_touch_copy(conn, customer, contact, *, warm_context=None,
                         rejection_info=None, parallel_recipient=False,
                         trial_inquiry_mode=False):
    """Customer-specific language only; Provider cannot qualify or approve.

    The caller runs this before BEGIN IMMEDIATE and at most once per cycle.
    AI failure or uncertainty leaves the customer in the research/retry queue;
    no generic or fixed template email may enter human review.
    """
    provider=AIP.provider_status()
    if AIP.quota_wait_state("generate_initial_outreach_v1"):
        return None,None,"provider_quota_wait"
    if (not provider.get("callable") or provider.get("mode") in
            ("fake","disabled","off","none")):
        return None,None,"provider_unavailable"
    warm_context=warm_context or {}
    # Specialized authorized replacement and parallel-contact workflows
    # retain their own duplicate/capacity/lifecycle decisions; they still
    # require the live recipient and sender to be valid before writing.
    if callable(getattr(conn,"execute",None)):
        import email_generation_preflight as PRE
        admission=PRE.new_first_touch(conn,customer,contact,parallel=True,
            check_generic=False,check_capacity=False,check_lifecycle=False,
            explicit_parallel_owner_action=parallel_recipient)
        if not admission["allowed"]:
            if rejection_info is not None:rejection_info["reasons"]=admission.get("reasons") or [admission["blocked"]]
            return None,None,admission["blocked"]
    from lanjing_historical_referral_intelligence import (
        provider_history_pack,recipient_block,
    )
    historical=warm_context.get("full_historical_relationship")
    if not historical:
        # Do not use the company classification in place of the immutable
        # complete customer relationship ledger. A missing archive is NOT a
        # reason to fall back to a generic 'who handles purchasing' message.
        try:
            # This is the Lanjing prospect lane, including genuinely NEW
            # clients with no old Luoke ID. The legacy _facts() default
            # require_link=True silently blocked their Provider drafts with
            # historical_context_unavailable even after a verified recipient
            # passed the contact review. Still reconcile any real historical
            # match and restrictions when one exists.
            checked,archive=FIRST._facts(
                conn,customer["id"],contact.get("email") or "",
                require_link=False)
            from lanjing_historical_referral_intelligence import (
                recipient_block,relationship_first_touch_block)
            if recipient_block(archive,
                   company_domain=checked.get("domain") or "",
                   to_addr=contact.get("email") or ""):
                return None,None,"historical_referral_already_completed"
            if relationship_first_touch_block(
                    conn,checked,archive,contact.get("email") or ""):
                return None,None,"historical_referral_already_completed"
            historical=provider_history_pack(
                archive,company_domain=checked.get("domain") or "")
        except Exception:
            return None,None,"historical_context_unavailable"
    elif (historical.get("explicit_customer_referral") or {}).get("known"):
        known=historical["explicit_customer_referral"]
        permitted={x["email"] for x in known.get("targets",[])}
        if str(contact.get("email") or "").lower() not in permitted:
            # A *newer independently verified* named Lanjing buyer can
            # supersede a restricted old Luoke referral. Verify via the
            # shared cross-company resolver, never prompt-only reasoning.
            try:
                from lanjing_historical_referral_intelligence import relationship_first_touch_block
                checked,archive=FIRST._facts(
                    conn,customer["id"],contact.get("email") or "",
                    require_link=False)
                blocked=relationship_first_touch_block(
                    conn,checked,archive,contact.get("email") or "")
            except Exception:
                return None,None,"historical_context_unavailable"
            if blocked:
                return None,None,"historical_referral_already_completed"
    prepared=prepare_copy_context(conn,customer,contact,historical=historical,warm_context=warm_context,
        parallel_recipient=parallel_recipient,trial_inquiry_mode=trial_inquiry_mode,rejection_info=rejection_info)
    if prepared is None:return None,None,"employee_sender_identity_not_ready"
    (context, sender, binding, catalog, intro_only, offerable_products, preselected_offers, portfolio_offers, application_options, technical_hypothesis_offers, grade_decisions, recipient_grade_verified, category_only_families, allowed_codes, priority_codes, product_decision, gateway)=prepared
    import buyer_product_decision_service as BUYER_DECISION
    import first_touch_commercial_writing as COMMERCIAL
    import first_touch_grade_confidence as GRADE_CONF
    # Central rejection cache shared by ALL first-touch entrypoints:
    # activation, official contact, bounced-recipient recovery and other
    # delegated workers. A lane-specific guard alone cannot stop another
    # workflow from buying the same rejected text on each scheduler tick.
    import provider_efficiency_guard as EFFICIENCY
    import provider_skill_retrieval as SKILL_SOURCES
    shared_task="generate_initial_outreach_v1:central_copy_gate"
    # Some historical unit fixtures pass None/sentinel instead of an SQL
    # connection; production workers always supply a real database handle.
    guard_active=callable(getattr(conn,"execute",None))
    copy_digest=copy_context_digest(conn,customer,contact,historical,prepared)
    replay_receipt=str(warm_context.get("verified_provider_receipt_replay") or "")
    # A previously VERIFIED, complete Provider receipt can be revalidated
    # after repairing a deterministic false positive, without spending a
    # second model call. This is never a general rejection-cache bypass:
    # only the normal owner-scoped CRM recovery may supply this marker.
    if replay_receipt:
        import lanjing_inplace_grade_recovery as INPLACE
        if (customer["id"]!=INPLACE.CUSTOMER_ID or
                not INPLACE.eligible(conn,claimed=True,revision="natural") or
                not INPLACE.validated_replay_receipt(conn,replay_receipt)):
            if rejection_info is not None:
                rejection_info["reasons"]=["verified_receipt_replay_invalid"]
            return None,None,"provider_copy_rejected"
    elif guard_active and not EFFICIENCY.can_attempt(
            conn,customer["id"],copy_digest,task_name=shared_task):
        if rejection_info is not None:
            rejection_info["reasons"]=["identical_source_rejected_by_central_gate"]
        return None,None,"provider_copy_rejected_cached"
    try:
        if replay_receipt:
            proposal=AIP.load_completed_initial_outreach_receipt(replay_receipt)
        else:
            import ai_writing_first_touch_adapter as THREE_LAYER
            proposal=THREE_LAYER.generate(
                conn,customer,contact,context,
                legacy_provider=AIP.generate_initial_outreach,
                trace=rejection_info)
        return review_copy_proposal(conn,customer,contact,proposal,prepared,historical=historical,
            warm_context=warm_context,trial_inquiry_mode=trial_inquiry_mode,rejection_info=rejection_info,copy_digest=copy_digest)
    except Exception as exc:
        return _copy_provider_failure(conn,customer,copy_digest,exc,rejection_info,guard_active)


def _copy_provider_failure(conn,customer,copy_digest,exc,rejection_info,guard_active,*,yield_repository=None):
    import provider_efficiency_guard as EFFICIENCY
    shared_task="generate_initial_outreach_v1:central_copy_gate"
    # A Provider outage is not permission to bypass evidence/approval.
    # Durable receipt is a PAID-CALL uncertainty, not a copy-policy
    # rejection or an unqualified buyer. Never claim a new invocation,
    # erase receipt records, or spend another request for the same key.
    if ("Identical Provider request already in flight or interrupted" in str(exc)
            or "Previous Provider call has uncertain receipt" in str(exc)):
        if rejection_info is not None:
            rejection_info["reasons"]=["provider_receipt_unsettled"]
        return None,None,"provider_receipt_unsettled"
    if isinstance(exc,AIP.ProviderQuotaError):
        if "缺少已授权公司域名" in str(exc):
            if rejection_info is not None:
                rejection_info["reasons"]=["official_company_domain_unverified"]
            return None,None,"official_company_domain_unverified"
        return None,None,"provider_quota_wait"
    from ai_mail_validation_log import safe
    if rejection_info is not None:
        rejection_info["reasons"]=[type(exc).__name__+": "+safe(exc,250)]
    if (rejection_info is not None and rejection_info.get("three_layer_result_received")
            and rejection_info.get("three_layer_writer_failure")):
        if guard_active:
            EFFICIENCY.mark(conn,customer["id"],copy_digest,
                "provider_copy_rejected",reason=safe(exc,250),task_name=shared_task,repository=yield_repository)
        return None,None,"provider_result_evidence_review"
    if guard_active:
        EFFICIENCY.mark(conn,customer["id"],copy_digest,
            "provider_error",reason=type(exc).__name__+": "+safe(exc,200),
            task_name=shared_task,repository=yield_repository)
    return None,None,"provider_error"


def reconcile_missing_review_drafts(conn, *, apply=False):
    """Detect never-created emails behind false review-ready tasks.

    One safe replay is allowed; another orphan escalates to a real needs-human
    issue. Never changes contacts, suppression, approval, or outbox records.
    Only applies to this exact official-research review task signature.
    """
    import datetime as dt
    cutoff=(dt.datetime.now()-dt.timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    rows=[dict(x) for x in conn.execute(
        """SELECT t.id,t.customer_id FROM tasks t
           WHERE t.task_type='first_touch' AND t.status='open'
             AND t.processing_state='awaiting_email_approval'
             AND t.action IN ('审核官网新客户首封开发邮件','审核澜晶存量客户首封开发邮件')
             AND (t.note LIKE '官网正式联系人独立 MX 已通过%' OR t.note LIKE '存量历史联系人已独立核验%')
             AND t.created_at<=?
             AND NOT EXISTS(SELECT 1 FROM email_outbox e
                            WHERE e.task_id=t.id OR e.customer_id=t.customer_id)
           ORDER BY t.id LIMIT 15""",(cutoff,))]
    outcomes=[]
    for task in rows:
        earlier=conn.execute(
            """SELECT 1 FROM tasks WHERE customer_id=? AND id<>?
               AND task_type='first_touch'
               AND processing_state='orphaned_draft_missing'
               LIMIT 1""",(task["customer_id"],task["id"])).fetchone()
        escalated=bool(earlier)
        outcomes.append({"task_id":task["id"],"customer_id":task["customer_id"],
                         "status":"human_review" if escalated else "safe_retry"})
        if apply:
            stamp=now_str()
            conn.execute(
                """UPDATE tasks
                   SET status=?,processing_state=?,kind=?,
                       requires_approval=0,is_send=0,updated_at=?,
                       note=note||?
                   WHERE id=? AND status='open'
                     AND processing_state='awaiting_email_approval'""",
                ("open" if escalated else "cancelled",
                 "needs_human" if escalated else "orphaned_draft_missing",
                 "action" if escalated else "waiting",stamp,
                 ("\\nCRM发现第二次审核任务无对应邮件：暂停自动重试，"
                  "请人工排查草稿构建门禁；从未发送。" if escalated else
                  "\\nCRM发现审核任务无对应邮件：关闭假待审批记录，"
                  "允许按原有审批与联系限制自动重试一次；从未发送。"),
                 task["id"]))
    if apply and outcomes:conn.commit()
    return {"ok":True,"count":len(outcomes),"items":outcomes,
            "outbound_created":False,"approved":False,"sent":False}


def prepare_batch(*, limit: int=DRAFT_BATCH) -> dict:
    conn=get_conn()
    out=[]
    try:
        FIRST._scope(conn)
        corrected=reconcile_missing_review_drafts(conn,apply=True)
        if conn.in_transaction:
            conn.commit()
        import provider_efficiency_guard as EFFICIENCY
        import provider_skill_retrieval as SOURCE_SKILLS
        skill_revision=SOURCE_SKILLS.source_revision(AIP.LBC.SKILL_PATHS)
        ai_attempts=0
        ai_accepted=0
        call_budget=max(1,min(int(limit),DRAFT_BATCH))
        reuse_blocked=0
        from lanjing_retained_ai_fit_service import grounded_evidence,positive_review
        import lanjing_generic_recipient_review as GENERIC_REVIEW
        preflight=preview_backfill(conn,limit=150)
        candidates=_rows(conn,unverified=False,limit=max(30,call_budget*10))
        # Evidence-grounded commercial relevance and procurement contacts
        # outrank an unqualified company gateway. Rejected identical sources
        # are skipped before any model inference.
        candidates.sort(key=lambda pair:(
            not positive_review(conn,pair[1]["id"]),
            str(pair[0].get("role_class") or "") not in ("采购","R&D"),
            not bool(pair[0].get("name")),
            pair[1]["id"]))
        import daily_outreach_planner as PLANNER
        if PLANNER.mode()=="on" and len(candidates)>=2:
            wrapped=[{"customer_id":pair[1]["id"],"pair":pair} for pair in candidates]
            ordered=PLANNER.reorder_with_country_cap(
                conn,wrapped,customer_key="customer_id",due_key=None,batch_slots=max(6,call_budget))
            candidates=[w["pair"] for w in ordered]
        import release_drain as DRAIN
        for contact,customer in candidates:
            if DRAIN.holding("crm"):break
            if ai_attempts>=call_budget:break
            generic_check=GENERIC_REVIEW.before_new_cold_draft(
                conn,customer["id"],contact["email"])
            if not generic_check["allowed"]:
                out.append({"customer_id":customer["id"],
                            "blocked":"better_contact_requires_review",
                            "recipient_review":generic_check})
                continue
            approval_budget=BUDGET.check(conn,"email",customer_id=customer["id"])
            if not approval_budget["allowed"]:continue
            # Preserve five review slots for priority warm/referred customers
            # while their contact preflight is still active. Cold drafts
            # cannot starve warm pricing/sample relationships of capacity.
            if BUDGET.CONFIG.per_account(conn,"email"):
                warm_pending=conn.execute(
                    "SELECT 1 FROM tasks t JOIN customers c ON c.id=t.customer_id "
                    "WHERE t.task_type='lanjing_development_activate' AND t.status='open' "
                    "AND t.processing_state='contact_preflight' AND c.owner_user_id=? LIMIT 1",
                    (customer.get("owner_user_id"),)).fetchone()
            else:
                warm_pending=conn.execute(
                    "SELECT 1 FROM tasks WHERE task_type='lanjing_development_activate' "
                    "AND status='open' AND processing_state='contact_preflight' LIMIT 1"
                ).fetchone()
            if warm_pending and approval_budget["remaining"]["email"]<=5:continue
            try:
                checked,history=FIRST._facts(conn,customer["id"],contact["email"])
                from lanjing_historical_referral_intelligence import provider_history_pack
                historical=provider_history_pack(
                    history,company_domain=checked.get("domain") or "")
                trusted=grounded_evidence(conn,customer["id"])
                evidence_for_digest={**historical,
                                     "grounded_official_fit_refs":trusted}
                digest=EFFICIENCY.evidence_digest(
                    customer,contact,evidence_for_digest,prompt_version=VERSION,
                    model=AIP.current_model(),
                    seller_catalogue_revision=EFFICIENCY.seller_catalogue_revision(conn),
                    skill_source_revision=skill_revision)
                if not EFFICIENCY.can_attempt(conn,customer["id"],digest):
                    reuse_blocked+=1
                    continue
                if not AIP.provider_status().get("callable"):
                    break
                import email_generation_preflight as PRE
                admission=PRE.new_first_touch(conn,customer,contact)
                if not admission["allowed"]:
                    if str(admission.get("blocked","")).startswith("qev_"):
                        # This lane owns the transaction; persist verification
                        # admission before skipping generation.
                        conn.commit()
                    out.append({"customer_id":customer["id"],**admission})
                    continue
                # Re-check all history, current contact flag, and customer
                # lifecycle again before insertion, then use CRM's canonical
                # draft constructor and approval gates.
                # Every first-contact email must be authored by the routed
                # Codex/AI Provider. No deterministic wording fallback.
                # Do not hold BEGIN IMMEDIATE during inference.
                if conn.in_transaction:
                    conn.commit()
                ai_attempts+=1
                diagnostics={}
                context={"full_historical_relationship":historical}
                if trusted:context["evidence"]=trusted
                subject,body,copy_origin=_ai_first_touch_copy(
                    conn,customer,contact,warm_context=context,
                    rejection_info=diagnostics)
                if copy_origin=="provider_quota_wait":
                    ai_attempts-=1
                    out.append({"customer_id":customer["id"],"blocked":copy_origin})
                    break
                if copy_origin!="ai_provider":
                    EFFICIENCY.mark(conn,customer["id"],digest,copy_origin,
                        reason=",".join(diagnostics.get("reasons") or [copy_origin]))
                    out.append({"customer_id":customer["id"],"blocked":copy_origin})
                    continue
                ai_accepted+=1
                errors=FIRST.copy_errors(subject,body)
                if errors:
                    EFFICIENCY.mark(conn,customer["id"],digest,"copy_policy",
                                    reason=",".join(str(e)[:90] for e in errors))
                    out.append({"customer_id":customer["id"],"blocked":"copy_policy"});continue
                conn.execute("BEGIN IMMEDIATE")
                current=dict(conn.execute("SELECT * FROM contacts WHERE id=?",
                     (contact["id"],)).fetchone())
                if (current["verify_result"]!="通过" or current["is_do_not_send"]
                        or current["email_mx"]!=1 or not current["verified_at"]
                        or conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=?",
                         (customer["id"],)).fetchone()):
                    conn.rollback();continue
                task_id=IdGen(conn,"tasks","TSK").next()
                now=now_str()
                source_kind=_source_kind(current)
                official_page=(current["source"][len(SOURCE):]
                               if source_kind=="verified_official" else None)
                action=("审核官网新客户首封开发邮件" if official_page
                        else "审核澜晶存量客户首封开发邮件")
                note=("官网正式联系人独立 MX 已通过；" if official_page else
                      "存量历史联系人已独立核验；")
                conn.execute(
                    """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                          status,is_send,task_type,processing_state,
                          requires_approval,note,created_at,updated_at)
                       VALUES(?,?,?,?,'waiting','B','open',0,'first_touch',
                              'awaiting_email_approval',1,?,?,?)""",
                    (task_id,customer["id"],action,now,
                     note+"通用开发不暗示原洛可关系；"
                     "任何邮件必须人工批准并按客户当地工作时间发送。",
                     now,now)
                )
                draft={
                    "subject":subject,"body":body,
                    "sender_binding":diagnostics.get("sender_binding"),
                    "provider":{"mode":AIP.provider_status()["mode"],
                                "model":AIP.provider_status()["effective_model"]},
                    "prompt_version":VERSION,
                    "audit_reason":"澜晶独立核验的客户正式联系人；只基于公司行业"
                                   "提出采购负责人的确认请求，未假定其采购型号；人工审批",
                    "metadata":{
                        "company_id":"LANJING","workflow":VERSION,
                        "contact_origin_kind":source_kind,
                        "copy_origin":copy_origin,
                        "provider_research":diagnostics.get("provider_research"),
                        "provider_audit":diagnostics.get("provider_audit"),
                        "official_contact_url":official_page,
                        "mx_verified":True,"product_claims":[],
                        "human_approval_required":True,
                        "no_legacy_relationship_claim":True,
                        "cadence_after_actual_send":[7,15,30],
                    }
                }
                result=AWS._create_email_draft(
                    conn,customer,current,task_id,current["id"],
                    "not_contacted",draft,actor="lanjing_research_activation"
                )
                if not result.get("created"):
                    conn.rollback()
                    blocked_reason = str(result.get("blocked") or "draft_guard")
                    if "approval_cap_reached" not in blocked_reason:
                        EFFICIENCY.mark(conn,customer["id"],digest,"approval_policy",
                                        reason=blocked_reason)
                    out.append({"customer_id":customer["id"],
                                "blocked":blocked_reason[:80]})
                    continue
                mail=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                    (result["outbox_id"],)).fetchone())
                blockers=FIRST.approval_errors(conn,mail)+EOS.outbound_closing_errors(mail,conn=conn)
                if blockers or EOS.compute_content_hash(mail)!=mail["content_hash"]:
                    conn.rollback()
                    EFFICIENCY.mark(conn,customer["id"],digest,"approval_policy",
                                    reason=",".join(str(b)[:110] for b in blockers) or "content_hash")
                    out.append({"customer_id":customer["id"],"blocked":"approval_policy"})
                    continue
                conn.commit()
                EFFICIENCY.mark(conn,customer["id"],digest,"draft_created",
                                reason="awaiting_human_approval")
                out.append({"customer_id":customer["id"],"customer_name":customer["name"],
                            "outbox_id":result["outbox_id"],"status":"awaiting_approval"})
            except Exception as exc:
                conn.rollback()
                out.append({"customer_id":customer["id"],
                            "blocked":f"{type(exc).__name__}:{exc}"[:160]})
        return {"ok":True,"created":sum("outbox_id" in x for x in out),
                "items":out,"missing_review_reconciliation":corrected,
                "preflight_supply":preflight,
                "identical_rejections_skipped":reuse_blocked,
                "ai_provider_attempted":ai_attempts,
                "ai_provider_copy_accepted":ai_accepted,
                "approved":False,"sent":False}
    finally:conn.close()
