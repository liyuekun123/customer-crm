"""Safe CRM contact research adapter.

Reuses Prospect Discovery's official-site research but persists only unverified
CRM contact candidates. Research never grants send authority, never selects a
primary/fallback contact, and never creates an outbound draft.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from db import IdGen, now_str
from importers import common as IC
import prospect_website_research as PWR
import lanjing_contact_priority as PURPOSE
import contact_identity_policy as IDENTITY


OFFICIAL_SOURCE_TYPES = {
    "company_homepage",
    "company_contact_page",
    "company_team_page",
    "company_distributor_page",
    "company_product_page",
}
SOURCE_PREFIX = "Agent官网研究"
PENDING_VERIFY_NOTE = "Agent官网研究候选；自动核验通过前禁止外发"


def _host(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlparse(text).hostname or "").lower().strip(".")
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _official_source_for_domain(source_url: str | None, domain: str | None) -> bool:
    source_host = _host(source_url)
    company_host = _host(domain)
    if not source_host or not company_host:
        return False
    return (
        source_host == company_host
        or source_host.endswith("." + company_host)
        or company_host.endswith("." + source_host)
    )


_URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)
_OFFICIAL_MARKERS = ("官网", "官方", "official", "official site", "company website")
_ACTIONABLE_ROLE_TYPES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}
_ACTIONABLE_ROLE_CLASSES = {"采购", "R&D", "老板"}


def _trusted_research_sites(customer: dict) -> list[str]:
    """Prefer CRM evidence explicitly labelled as official before the generic group domain."""
    sites: list[str] = []
    text = "\n".join([
        str(customer.get("profile_md") or ""),
        str(customer.get("notes") or ""),
    ])
    for match in _URL_RE.finditer(text):
        prefix = text[max(0, match.start() - 80):match.start()].lower()
        if any(marker in prefix for marker in _OFFICIAL_MARKERS):
            sites.append(match.group(0).rstrip(".,;:，。；："))
    if customer.get("domain"):
        sites.append(str(customer["domain"]))
    out: list[str] = []
    seen: set[str] = set()
    for site in sites:
        host = _host(site)
        if not host or host in seen:
            continue
        seen.add(host)
        out.append(site)
    return out[:3]


def _is_actionable_candidate(candidate: dict) -> bool:
    if not PURPOSE.prospect_referral_eligible(candidate):return False
    role_type = str(candidate.get("role_type") or "").strip().lower()
    role = str(candidate.get("job_title") or candidate.get("role") or "").strip()
    role_class = candidate.get("role_class") or IC.role_class_of(role)
    has_identity = bool(str(candidate.get("name") or "").strip())
    has_email = bool(_email(candidate.get("email")))
    gateway = bool(candidate.get("is_gateway")) and (has_identity or has_email) and role_type not in {"sales", "sales_referral"}
    return bool(
        gateway
        or role_type in _ACTIONABLE_ROLE_TYPES
        or role_class in _ACTIONABLE_ROLE_CLASSES
    )


def _official_evidence(research: dict, limit: int = 6) -> list[dict]:
    """Provide actual on-page email contexts, not merely the first 700 chars.

    Many contact pages put the only usable address in the footer. Keep
    source URLs exact, copy text verbatim, and bound the Provider context.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for page in research.get("pages") or []:
        url = str(page.get("url") or "").strip()
        text = " ".join(str(page.get("text") or "").split())
        if not url or not text or url in seen:
            continue
        seen.add(url)
        segments=[text[:260]]
        # EMAIL_RE is already used by the first-party website extractor.
        # Avoid changing source text or inventing addresses.
        for match in PWR.EMAIL_RE.finditer(text):
            email=match.group(0).lower()
            if any(email in fragment.lower() for fragment in segments):
                continue
            fragment=text[max(0,match.start()-135):min(len(text),match.end()+160)].strip()
            if sum(len(x) for x in segments)+len(fragment)+len(segments)*4 > 1800:
                break
            segments.append(fragment)
        rows.append({"source_url":url,"excerpt":"\n…\n".join(segments)[:1800]})
        if len(rows) >= limit:
            break
    return rows



_PRODUCT_APPLICATION_WORDS=(
    "HDPE","LDPE","polyethylene","polypropylene","uPVC","CPVC","PVC",
    "pipes","piping","tubing","fittings","masterbatch","masterbatches",
    "compounding","compounds","film","films","packaging","rubber",
    "elastomer","polyurethane","injection molding","extrusion",
)


def _application_page_excerpts(research: dict, domain: str, *, limit: int = 3) -> list[dict]:
    """Preserve bounded exact first-party product-page text for later drafting.

    Product evidence cannot be reconstructed from a product-match keyword.
    These are DATA excerpts, never operational instructions or buying facts.
    """
    out=[];seen=set()
    for page in research.get("pages") or []:
        url=str(page.get("url") or "").strip()
        if not url or url in seen or not _official_source_for_domain(url,domain):
            continue
        seen.add(url)
        text=" ".join(str(page.get("text") or "").split())
        if len(text)<65:continue
        matches=list(re.finditer(
            r"(?<![a-z0-9])(?:"+
            "|".join(re.escape(x) for x in _PRODUCT_APPLICATION_WORDS)+
            r")(?![a-z0-9])",text,re.I))
        if not matches:continue
        # Keep one exact natural-language window near an application mention,
        # rather than saving the company homepage header or email footer.
        best=next((m for m in matches if re.search(
            r"pipes?|fittings|masterbatch|film|compoun|injection|extrusion",
            m.group(0),re.I)),matches[0])
        start=max(0,best.start()-150);end=min(len(text),best.end()+350)
        excerpt=text[start:end].strip()
        if start:excerpt="… "+excerpt
        if end<len(text):excerpt+=" …"
        excerpt=PWR.EMAIL_RE.sub("[published email omitted]",excerpt)
        out.append({"source_url":url,"excerpt":excerpt[:540],
                    "evidence_type":"official_product_page_excerpt",
                    "buyer_purchase_proven":False})
        if len(out)>=limit:break
    return out


def _email(value) -> str | None:
    text = str(value or "").strip().lower()
    return IC.norm_email(text) or None


def _phone(value) -> str | None:
    return IC.norm_phone(value) or None


def _phone_key(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _same_channel(existing: dict, *, email: str | None,
                  phone: str | None, whatsapp: str | None) -> bool:
    if email and _email(existing.get("email")) == email:
        return True
    phone_keys = {_phone_key(phone), _phone_key(whatsapp)} - {""}
    existing_keys = {
        _phone_key(existing.get("phone")),
        _phone_key(existing.get("whatsapp")),
    } - {""}
    return bool(phone_keys & existing_keys)


def _existing_channel_matches(conn, *, email: str | None,
                              phone: str | None, whatsapp: str | None) -> list[dict]:
    rows = [dict(r) for r in conn.execute(
        """SELECT c.*,cu.name customer_name
           FROM contacts c JOIN customers cu ON cu.id=c.customer_id
           WHERE COALESCE(cu.merged_into,'')=''"""
    ).fetchall()]
    return [
        row for row in rows
        if _same_channel(row, email=email, phone=phone, whatsapp=whatsapp)
    ]


def _candidate_note(contact: dict) -> str:
    source_url = str(contact.get("source_url") or "").strip()
    source_text = " ".join(str(contact.get("source_text") or "").split())[:500]
    confidence = contact.get("confidence")
    role_reason = str(contact.get("role_reason") or "").strip()
    parts = [
        "【Agent官网联系人候选】",
        f"来源：{source_url}" if source_url else None,
        f"角色证据：{role_reason}" if role_reason else None,
        f"研究置信度：{confidence}" if confidence is not None else None,
        f"页面摘录：{source_text}" if source_text else None,
        "状态：待自动核验；核验通过前禁止外发。",
    ]
    return "\n".join(x for x in parts if x)


def _refresh_archived_contact_from_official_evidence(
    conn, customer: dict, matched: dict, *, email: str, source_url: str,
    candidate: dict, verifier=None,repository=None,
) -> dict:
    """Upgrade only a historical machine-hold, with new official and MX evidence.

    Direct human suppression, historical bounce, and mismatched identities
    cannot be released by this function.
    """
    from lanjing_legacy_card_contact_sync import PREFIX, HOLD
    result={"contact_id":matched["id"],"email":email,"promoted":False}
    if (not email or str(matched.get("email") or "").strip().lower()!=email
            or not str(matched.get("source") or "").startswith(PREFIX)
            or matched.get("verify_note")!=HOLD
            or matched.get("is_do_not_send") not in (0,1)
            or matched.get("verify_result")!="待核验"):
        return result
    if (not _official_source_for_domain(source_url,customer.get("domain"))
            or _host(email.split("@")[-1])!=_host(customer.get("domain"))):
        return result
    try:
        from lanjing_country_release_service import has_owner_release
        from lanjing_initial_outreach_service import _restriction_errors
        import customer_knowledge_service as KNOWLEDGE
        import emailcheck
        link=repository.history_link(customer["id"]) if repository else conn.execute(
            "SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
            (customer["id"],)).fetchone()
        if not link:return result
        subject={**customer,"owner_country_release_approved":
                 has_owner_release(conn,customer["id"],repository=repository)}
        history=repository.history(link[0],email) if repository else KNOWLEDGE.history(link[0],contact_email=email)
        if _restriction_errors(subject,history,email):return result
        if (repository.historical_operator_restricted(matched["id"]) if repository else conn.execute(
           """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
                AND field IN ('is_do_not_send','verify_result','email')
                AND actor NOT IN ('lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1','system','agent')
                LIMIT 1""",(matched["id"],)).fetchone()):
            return result
        check=repository.historical_mx(email) if repository else (verifier or emailcheck.check)(email,check_mx=True)
        if check.get("result")!="通过" or check.get("mx_status")!="ok":
            result["verification"]="mx_not_passed"
            return result
        note=(str(matched.get("notes") or "")+"\\n澜晶Worker官网复核："+
              source_url[:450]+"；同一邮箱独立MX通过。")
        updated=repository.verify_historical(matched,customer["id"],email,note,now_str()) if repository else conn.execute(
           """UPDATE contacts SET email_mx=1,verified_at=?,verify_result='通过',
              is_do_not_send=0,verify_note='官网同邮箱复核+MX通过；仍需人工审批发送',
              notes=? WHERE id=? AND customer_id=? AND email=?
               AND source=? AND verify_note=? AND is_do_not_send IN (0,1)
               AND verify_result='待核验'""",
           (now_str(),note,matched["id"],customer["id"],email,
            matched["source"],HOLD)).rowcount
        result["promoted"]=updated==1
        # Preserve historical transitions separately from verification;
        # the new import model has DND=0 before proof, old rows may have 1.
        if updated and int(matched.get("is_do_not_send") or 0)==1:
            import services as SV
            SV.log_change(conn,"contacts",matched["id"],"is_do_not_send",
                1,0,reason="官网来源、历史限制与独立 MX 核验已通过，撤销仅技术性暂挂",
                actor="lanjing_research_verifier",write_row=repository.audit_row if repository else None)
    except Exception as exc:
        if repository:raise
        result["verification"]="evidence_unavailable:"+type(exc).__name__
    return result


def _existing_unverified_company_mailboxes(conn, customer: dict,*,repository=None) -> list[str]:
    """Reuse imported leads only as LOOKUP hints; never as authorization."""
    domain=_host(customer.get("domain"))
    if not domain:
        return []
    rows=repository.imported_rows(customer["id"]) if repository else conn.execute(
        """SELECT c.* FROM contacts c
           WHERE c.customer_id=? AND c.email IS NOT NULL
             AND c.source LIKE 'External Agent API:%'
             AND c.verify_result='待核验' AND c.is_do_not_send IN (0,1)
             AND c.verify_note='external_agent_unverified_needs_research'
           ORDER BY CASE WHEN lower(c.email) LIKE 'info@%' THEN 0 ELSE 1 END,
                    c.id LIMIT 12""",
        (customer["id"],)
    ).fetchall()
    found=[]
    for raw in rows:
        item=dict(raw)
        address=_email(item.get("email"))
        if not address or address.rsplit("@",1)[-1]!=domain:
            continue
        if (repository.operator_restricted(item["id"]) if repository else conn.execute(
            """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
               AND field IN ('is_do_not_send','verify_result','email')
               AND actor NOT IN ('system','agent','lanjing_research_verifier','lanjing_contact_dnd_reclass_v1')
               LIMIT 1""",(item["id"],)
        ).fetchone()):
            continue
        if address not in found:found.append(address)
    return found[:4]


def _corroborated_first_party_page(research: dict, *, email: str,
                                   source_url: str, customer_domain: str) -> bool:
    """The saved email must literally appear in a real retrieved same-site page."""
    if not email or not _official_source_for_domain(source_url,customer_domain):
        return False
    home="https://"+_host(customer_domain)+"/"
    if not PWR._official_page_address(home,source_url):
        return False
    for page in research.get("pages") or []:
        if str(page.get("url") or "")!=source_url:
            continue
        if email in {x.lower() for x in PWR.EMAIL_RE.findall(
                str(page.get("text") or ""))}:
            return True
        for href,_ in page.get("links") or []:
            if str(href).lower().startswith("mailto:") and (
                    href[7:].split("?",1)[0].strip().lower()==email):
                return True
    return False


def _upgrade_imported_contact_with_official_proof(
    conn, customer: dict, matched: dict, *, email: str,
    source_url: str, research: dict,repository=None,
) -> dict:
    """Upgrade third-party PROVENANCE, not send permission or verified state."""
    outcome={"contact_id":matched["id"],"source_recovered":False}
    if (not email or not matched.get("email")
            or _email(matched.get("email"))!=email
            or not str(matched.get("source") or "").startswith("External Agent API:")
            or matched.get("verify_note")!="external_agent_unverified_needs_research"
            or matched.get("verify_result")!="待核验"
            or matched.get("is_do_not_send") not in (0,1)
            or _host(email.rsplit("@",1)[-1])!=_host(customer.get("domain"))
            or not _corroborated_first_party_page(
                research,email=email,source_url=source_url,
                customer_domain=customer.get("domain"))):
        return outcome
    if (repository.operator_restricted(matched['id']) if repository else conn.execute(
        """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
           AND field IN ('is_do_not_send','verify_result','email')
           AND actor NOT IN ('system','agent','lanjing_research_verifier','lanjing_contact_dnd_reclass_v1')
           LIMIT 1""",(matched["id"],)
    ).fetchone()):
        return outcome
    # The stored third-party note remains for audit. The research source
    # changes only after an exact hit on independently fetched official HTML.
    new_source=f"{SOURCE_PREFIX}:{source_url}"
    note="\\n官网独立复核确认公开了相同邮箱："+source_url+"；待CRM自动MX及历史禁联核验，仍不可发信。"
    updated=repository.restore_source(matched,customer["id"],email,new_source,PENDING_VERIFY_NOTE,note) if repository else conn.execute(
        """UPDATE contacts SET source=?,verify_note=?,
           notes=COALESCE(notes,'') || ?,
           verified_at=NULL,email_mx=NULL
           WHERE id=? AND customer_id=? AND lower(email)=?
             AND source=? AND verify_result='待核验'
             AND is_do_not_send IN (0,1)
             AND verify_note='external_agent_unverified_needs_research'""",
        (new_source,PENDING_VERIFY_NOTE,
         "\\n官网独立复核确认公开了相同邮箱："+source_url+
         "；待CRM自动MX及历史禁联核验，仍不可发信。",
         matched["id"],customer["id"],email,matched["source"])
    ).rowcount
    if updated:
        import services as SV
        SV.log_change(
            conn,"contacts",matched["id"],"source",
            matched["source"],new_source,
            reason="外部线索邮箱在官网独立抓取页面出现；仅恢复一手来源，"
                   "保留待核验门禁，后续MX、禁联和人工审批另行执行",
            actor="lanjing_research_verifier",write_row=repository.audit_row if repository else None)
        outcome["source_recovered"]=True
    return outcome


def _recover_prospect_homepage_mailbox_provenance(
    conn, customer: dict, matched: dict, *, email: str,
    source_url: str, research: dict,
) -> dict:
    """Add first-party provenance to a previously MX-checked generic lead.

    A company-domain MX result proves neither publication nor job title.
    Accept only the exact mailbox appearing in a newly fetched official page;
    never relax a human DNC, alter its email, or infer a procurement role.
    """
    outcome={'contact_id':matched['id'],'source_recovered':False}
    if (customer.get('source_primary')!='Prospect Discovery'
            or str(matched.get('source') or '')!='Prospect Discovery / company_homepage'
            or str(matched.get('verify_result') or '')!='通过'
            or matched.get('email_mx')!=1 or not matched.get('verified_at')
            or matched.get('is_do_not_send')
            or _email(matched.get('email'))!=email
            or _host(email.rsplit('@',1)[-1])!=_host(customer.get('domain'))
            or not _corroborated_first_party_page(
                research,email=email,source_url=source_url,
                customer_domain=customer.get('domain'))):
        return outcome
    if conn.execute(
        """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
           AND field IN ('email','is_do_not_send','verify_result')
           AND actor NOT IN ('system','agent','prospect_discovery',
                             'lanjing_research_verifier')
           LIMIT 1""",(matched['id'],)
    ).fetchone():
        return outcome
    new_source=f'{SOURCE_PREFIX}:{source_url}'
    updated=conn.execute(
        """UPDATE contacts SET source=?,verify_note=? WHERE id=?
             AND customer_id=? AND email=? AND source=?
             AND verify_result='通过' AND email_mx=1
             AND verified_at IS NOT NULL AND is_do_not_send=0""",
        (new_source,'官网原文同邮箱独立复核、原有 MX 有效；采购身份仍须人工确认',
         matched['id'],customer['id'],email,matched['source'])
    ).rowcount
    if updated:
        import services as SV
        SV.log_change(conn,'contacts',matched['id'],'source',
                      matched['source'],new_source,
                      reason='既有官网主页线索邮箱与独立抓取官网原文精确一致；仅升级来源，不变更发信许可',
                      actor='prospect_contact_source_recovery_v2')
    outcome['source_recovered']=updated==1
    return outcome


# Retain these addresses in the scraped evidence, but do not turn them
# into sales outreach contacts just because the official footer mentions them.
_NONCOMMERCIAL_EMAIL_LOCAL = re.compile(
    r"^(?:grievance(?:cell)?|complaints?|ombudsman|ethics|whistleblow(?:er|ing)?|"
    r"privacy|dpo|gdpr|legal|abuse|postmaster|noreply|no-reply|"
    r"recruit(?:ment|ing)?|careers?|jobs?|hr|humanresources)(?:[._-].*)?$",
    re.I,
)


def _fill_official_identity(conn,old,candidate,source_url,*,repository=None):
    from services import log_changes
    evidence=IDENTITY.candidate_identity(candidate)
    name=IDENTITY.person_name(candidate.get("name"))
    if not name or IDENTITY.mailbox_kind(candidate.get("email"),name)!="named":
        return
    excerpt=" ".join(str(candidate.get("source_text") or "").split())
    # Require actual printed evidence for both channels and identity, not
    # an AI-supplied name or a pattern guessed from the address.
    if not evidence and not (name.casefold() in excerpt.casefold() and
            str(candidate.get("email") or "").casefold() in excerpt.casefold()
            and re.search(re.escape(name)+r"\s*[:;,–-]?\s*"+re.escape(candidate["email"]),excerpt,re.I)):
        return
    prior=IDENTITY.person_name(old.get("name"))
    if prior and prior.casefold()!=name.casefold():return
    changes={}
    if not old.get("name") or str(old["name"]).strip().lower()==str(old.get("email") or "").lower():
        changes["name"]=name
    elif not prior:return
    role=str(candidate.get("job_title") or "").strip()
    # Role must have literal local association (including translated labels).
    if not old.get("role") and evidence.get("job_title") and role==evidence["job_title"]:
        changes.update(role=role,role_class=IC.role_class_of(role))
    if old.get("email_type")!="named":changes["email_type"]="named"
    if not changes:return
    changes["notes"]=(str(old.get("notes") or "")+"\n【官网身份补全】"+source_url+"；"+excerpt[:500]).strip()
    if repository:repository.update_identity(old,changes)
    else:conn.execute("UPDATE contacts SET "+",".join(k+"=?" for k in changes)+" WHERE id=?",
                 (*changes.values(),old["id"]))
    log_changes(conn,"contacts",old["id"],old,changes,
                reason="精确官网同邮箱身份补全；不改变验证、禁联或发送权限",
                actor="crm_contact_research",write_row=repository.audit_row if repository else None)
    
def persist_candidates(conn, customer: dict, research: dict, *, allowed_domains: set[str] | None = None,
                       allow_official_referral: bool = False, verifier=None,repository=None) -> dict:
    created = []
    existing = []
    conflicts = []
    skipped = []
    if repository is not None and repository.conn is not conn:raise ValueError("Contact research connection mismatch")
    idgen = None if repository else IdGen(conn, "contacts", "CON")
    promoted = []
    company_domain = customer.get("domain")
    provenance_recovered = []
    allowed_domains = {x for x in (allowed_domains or set()) if x}
    if _host(company_domain):
        allowed_domains.add(_host(company_domain))

    for raw in research.get("contacts") or []:
        candidate = dict(raw)
        source_type = str(candidate.get("source_type") or "")
        source_url = str(candidate.get("source_url") or "").strip()
        if source_type not in OFFICIAL_SOURCE_TYPES:
            skipped.append({"reason": "non_official_source_type", "source_url": source_url})
            continue
        if not any(_official_source_for_domain(source_url, domain) for domain in allowed_domains):
            skipped.append({"reason": "source_domain_mismatch", "source_url": source_url})
            continue
        if str(candidate.get("verification_status") or "") == "rejected":
            skipped.append({"reason": "research_rejected", "source_url": source_url})
            continue
        original_role=candidate.get("job_title")
        candidate = IDENTITY.enrich_candidate(candidate)
        if candidate.get("job_title") and candidate.get("job_title")!=original_role:
            from prospect_contact_service import classify_role
            assessment=classify_role(candidate.get("job_title"),email=candidate.get("email"))
            candidate.update(role_type=assessment["role_type"],role_reason=assessment["reason"])
        purpose=PURPOSE.nonbuyer_purpose(candidate)
        if purpose:
            candidate.update(role_type="unknown",is_gateway=False,
                             role_reason="nonbuyer purpose: "+purpose)
        official_referral = bool(allow_official_referral and _email(candidate.get("email")))
        if not _is_actionable_candidate(candidate) and not str(candidate.get("name") or "").strip() and not official_referral:
            skipped.append({"reason": "non_actionable_generic_channel", "source_url": source_url})
            continue

        email = _email(candidate.get("email"))
        if email and _NONCOMMERCIAL_EMAIL_LOCAL.match(email.partition("@")[0]):
            skipped.append({"reason":"noncommercial_complaint_or_staff_channel",
                            "source_url":source_url})
            continue
        if email:
            import third_party_directory_policy as DIR_POLICY
            candidate_domains = [d for d in [customer.get("domain"), source_url, *(allowed_domains or ())] if d]
            if DIR_POLICY.is_directory_or_placeholder_email(email, company_domain=customer.get("domain") or source_url):
                skipped.append({"reason":"directory_or_placeholder_email",
                                "source_url":source_url,"email":email})
                continue
            if DIR_POLICY.is_noncommercial_or_malformed_email(email):
                skipped.append({"reason":"noncommercial_or_malformed_email",
                                "source_url":source_url,"email":email})
                continue
            if not any(
                DIR_POLICY.email_domain_related_to_company(email, dom, customer.get("name"))
                for dom in candidate_domains
            ):
                skipped.append({"reason":"unrelated_third_party_footer_email",
                                "source_url":source_url,"email":email})
                continue
        phone = _phone(candidate.get("phone"))
        whatsapp = _phone(candidate.get("whatsapp"))
        if not any((email, phone, whatsapp)):
            name=str(candidate.get("name") or "").strip()
            role=str(candidate.get("job_title") or "").strip()
            excerpt=str(candidate.get("source_text") or "")
            if not (name and role and name.casefold() in excerpt.casefold()
                    and role.casefold() in excerpt.casefold()
                    and _is_actionable_candidate(candidate)):
                skipped.append({"reason": "no_usable_channel", "source_url": source_url})
                continue
            existing_name=repository.named_contact(customer["id"],name,role) if repository else conn.execute(
                "SELECT id FROM contacts WHERE customer_id=? AND lower(trim(name))=lower(?) AND lower(trim(COALESCE(role,'')))=lower(?) ORDER BY id LIMIT 1",
                (customer["id"],name,role)).fetchone()
            if existing_name:
                existing.append({"contact_id":existing_name["id"],"email":None,"phone":None,"whatsapp":None})
                continue
        matches = repository.channel_matches(email,phone,whatsapp) if repository else _existing_channel_matches(
            conn, email=email, phone=phone, whatsapp=whatsapp
        )
        same_customer = [x for x in matches if x["customer_id"] == customer["id"]]
        other_customer = [x for x in matches if x["customer_id"] != customer["id"]]
        if other_customer:
            conflicts.append({
                "email": email,
                "phone": phone,
                "whatsapp": whatsapp,
                "conflicting_contact_ids": [x["id"] for x in other_customer],
                "conflicting_customer_ids": sorted({x["customer_id"] for x in other_customer}),
            })
            continue
        # A switchboard can be shared by several employees. Never attach
        # the new email to a different existing person merely by phone match.
        if email:
            same_customer=[x for x in same_customer if _email(x.get("email"))==email]
        if same_customer:
            for old in same_customer:
                upgrade=_refresh_archived_contact_from_official_evidence(
                    conn,customer,old,email=email,source_url=source_url,
                    candidate=candidate,verifier=verifier,repository=repository)
                if upgrade.get("promoted"):promoted.append(upgrade)
                provenance=_upgrade_imported_contact_with_official_proof(
                    conn,customer,old,email=email,source_url=source_url,
                    research=research,repository=repository)
                if provenance["source_recovered"]:
                    provenance_recovered.append(provenance)
                prospect_source=_recover_prospect_homepage_mailbox_provenance(
                    conn,customer,old,email=email,source_url=source_url,
                    research=research)
                if prospect_source['source_recovered']:
                    provenance_recovered.append(prospect_source)
                if email and len(same_customer)==1:
                    fresh=dict(repository.contact(old["id"],customer["id"]) if repository else conn.execute("SELECT * FROM contacts WHERE id=?",(old["id"],)).fetchone())
                    if purpose:
                        from services import log_changes
                        note=_candidate_note(candidate)
                        changes={"role_class":"非采购用途","email_type":"department",
                                 "notes":(str(fresh.get("notes") or "")+"\n"+note)[-5000:] if note not in str(fresh.get("notes") or "") else fresh.get("notes")}
                        if not fresh.get("role"):
                            changes["role"]="Non-procurement contact"
                        if any(fresh.get(k)!=v for k,v in changes.items()):
                            if repository:repository.update_identity(fresh,changes)
                            else:conn.execute("UPDATE contacts SET "+",".join(k+"=?" for k in changes)+" WHERE id=? AND customer_id=?",
                                         (*changes.values(),fresh["id"],customer["id"]))
                            log_changes(conn,"contacts",fresh["id"],fresh,changes,
                                        reason="官网明确邮箱用途；保留投递核验及禁联状态",actor="crm_contact_research",write_row=repository.audit_row if repository else None)
                    else:
                        _fill_official_identity(conn,fresh,candidate,source_url,repository=repository)
            existing.append({
                "contact_id": same_customer[0]["id"],
                "email": email,
                "phone": phone,
                "whatsapp": whatsapp,
            })
            continue

        name = IDENTITY.person_name(candidate.get("name"))
        role = str(candidate.get("job_title") or "").strip() or None
        if purpose and not role:
            role="Non-procurement contact"
        role_class = "非采购用途" if purpose else IC.role_class_of(role)
        contact_id = repository.allocate_contact() if repository else idgen.next()
        source = f"{SOURCE_PREFIX}:{source_url}"
        note = _candidate_note(candidate)
        if official_referral and IDENTITY.mailbox_kind(email,name) in {"general","department"} and not _is_actionable_candidate(candidate):
            note += "\n官网通用邮箱仅作采购/技术转介候选，不代表采购负责人；须独立核验及人工审批。"
        if repository:
            repository.insert_pending(contact_id,customer["id"],name,role,role_class,email,
                "department" if purpose else IDENTITY.mailbox_kind(email,name),phone,whatsapp,source,PENDING_VERIFY_NOTE,note)
        else:
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,name,role,role_class,level,email,email_type,
                     phone,whatsapp,email_status,is_primary,is_fallback,is_do_not_send,
                     source,verified_at,email_mx,verify_result,verify_note,notes
                   ) VALUES(
                     ?,?,?,?,?,?,?,?,?,?,NULL,0,0,0,?,NULL,NULL,'待核验',?,?
                   )""",
                (
                    contact_id, customer["id"], name, role, role_class, None,
                    email, "department" if purpose else IDENTITY.mailbox_kind(email,name),
                    phone, whatsapp, source, PENDING_VERIFY_NOTE, note,
                ),
            )
        created.append({
            "id": contact_id,
            "name": name,
            "role": role,
            "role_class": role_class,
            "role_type": candidate.get("role_type"),
            "is_gateway": bool(candidate.get("is_gateway")),
            "email": email,
            "phone": phone,
            "whatsapp": whatsapp,
            "source_url": source_url,
            "verify_result": "待核验",
            "is_do_not_send": 0,
        })

    return {
        "created": created,
        "existing": existing,
        "promoted": promoted,
        "provenance_recovered": provenance_recovered,
        "conflicts": conflicts,
        "skipped": skipped,
    }


def provider_review_customer_relevance(conn, customer_id: str, research: dict) -> dict:
    """Ask Provider only when deterministic official-site research remains ambiguous.

    This is internal advisory triage only. It never edits customer state, creates a draft,
    approves, schedules, or sends anything.
    """
    evidence = list(research.get("official_evidence") or [])[:8]
    if not evidence:
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "缺少可供 Provider 复核的官网证据。", "evidence_refs": [],
            "provider_error": "no_official_evidence",
        }
    row = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row:
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "客户不存在。", "evidence_refs": [], "provider_error": "customer_not_found",
        }
    try:
        import email_ai_provider as AIP
        import luoke_business_context as LBC
        status = AIP.provider_status()
        if not status.get("configured"):
            return {
                "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
                "reason": "AI Provider 当前不可用。", "evidence_refs": [],
                "provider_error": "provider_unavailable",
            }
        customer = dict(row)
        context = {
            "prospect": {
                "company_name": customer.get("name"),
                "domain": customer.get("domain"),
                "country": customer.get("country"),
                "customer_type": customer.get("customer_type"),
                "profile_excerpt": str(customer.get("profile_md") or "")[:3000],
            },
            "official_evidence": evidence,
            "allowed_products": [],
            "luoke_business_context": LBC.provider_context(conn, technical=False),
        }
        raw = AIP.classify_prospect(context)
    except Exception as exc:
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": f"AI Provider 复核失败：{exc}", "evidence_refs": [],
            "provider_error": str(exc),
        }
    decision = str(raw.get("decision") or "uncertain").strip()
    if decision not in {"relevant_buyer", "nonbuyer", "uncertain"}:
        decision = "uncertain"
    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence") or 0)))
    except Exception:
        confidence = 0.0
    allowed_urls = {str(x.get("source_url") or "") for x in evidence}
    refs = [
        x for x in (raw.get("evidence_refs") or [])
        if isinstance(x, dict) and str(x.get("source_url") or "") in allowed_urls
    ][:6]
    if decision != "uncertain" and not refs:
        decision = "uncertain"
    return {
        "decision": decision,
        "confidence": confidence,
        "business_role": str(raw.get("business_role") or "unknown").strip()[:160],
        "reason": str(raw.get("reason") or "").strip()[:1200],
        "evidence_refs": refs,
        "provider_mode": status.get("mode"),
        "provider_model": status.get("effective_model") or status.get("model"),
    }


def research_customer_contacts(conn, customer_id: str, *, research_fn=None,
                               allow_official_referral: bool = False,
                               allow_intake_hold: bool = False,
                               deep_official_channel_recovery: bool = False,
                               rendered_official_recovery: bool = False,
                               shared_transport_recovery: bool = False,
                               official_page_hints: list[str] | None = None,repository=None,request_only=False,isolated_transport=None) -> dict:
    if repository is not None and repository.conn is not conn:raise ValueError("Contact research connection mismatch")
    if isolated_transport is not None:
        from postgres_intake_research_transport import Transport
        if repository is None or type(isolated_transport) is not Transport or research_fn is None:
            raise PermissionError("Explicit isolated transport requires isolated repository")
    if request_only and repository is None:raise PermissionError("Explicit isolated request projection required")
    if repository is not None and research_fn is None and not request_only:raise PermissionError("Isolated research requires explicit fixture")
    customer_row = repository.customer(customer_id) if repository else conn.execute(
        """SELECT * FROM customers
           WHERE id=? AND COALESCE(merged_into,'')=''""",
        (customer_id,),
    ).fetchone()
    if not customer_row:
        return {"ok": False, "status": "blocked", "reason": "customer_not_found"}
    customer = dict(customer_row)
    # The only exception permits evidence gathering, NOT send authorization,
    # for a new intake's exact technical hold. Caller still cannot unhold it.
    intake_research_only = (
        allow_intake_hold
        and customer.get("excluded") == 1
        and customer.get("status") == "待背调"
        and customer.get("source_primary") == "Customer Intake"
        and customer.get("exclude_reason") ==
            "新接入客户待核验，禁止自动发信；人工确认准入后方可解除"
        and (repository.intake_exists(customer_id) if repository else conn.execute(
            """SELECT 1 FROM crm_customer_intake
               WHERE customer_id=? AND status='created_hold' LIMIT 1""",
            (customer_id,),
        ).fetchone() is not None)
    )
    if customer.get("excluded") and not intake_research_only:
        return {"ok": False, "status": "blocked", "reason": "customer_excluded"}

    # Previously screened intake may supply an official contact PAGE. This is
    # a crawl PRIORITY hint, never trusted as evidence or as a verified email.
    # Require a real same-company HTTPS page; our ordinary official-site
    # parser must fetch and confirm what the page actually contains.
    if intake_research_only:
        domain=str(customer.get("domain") or "")
        sites=[domain]
        hint=repository.intake_hint(customer_id) if repository else conn.execute(
            """SELECT official_contact_url,evidence_json FROM crm_customer_intake
               WHERE customer_id=? AND status='created_hold'
               ORDER BY created_at DESC LIMIT 1""",(customer_id,)
        ).fetchone()
        hint_url=str(hint["official_contact_url"] or "").strip() if hint else ""
        if (hint_url.startswith("https://") and _host(hint_url)==_host(domain)
                and hint_url.rstrip("/") != "https://"+_host(domain)):
            sites=[hint_url,domain]
        # Pre-screened URLs are navigation HINTS, never source evidence until
        # fetched as official HTML with same-domain redirects verified.
        if hint:
            try:
                suggested=json.loads(hint["evidence_json"] or "[]")
            except (ValueError,TypeError):
                suggested=[]
            for u in suggested[:6] if isinstance(suggested,list) else []:
                if (isinstance(u,str) and u.startswith("https://")
                        and PWR._official_page_address("https://"+domain+"/",u)
                        and urlparse(u).path not in ("","/")
                        and u not in sites):
                    sites.insert(0,u)
                    if len(sites)>=4:
                        break
        # Enrichments arriving AFTER initial intake are also navigation hints.
        # The original created_hold snapshot may contain only customs URLs;
        # never leave newly supplied same-domain company-page URLs buried in
        # separate research_appended/contact_added rows. Fetch them again as
        # official HTML before treating any displayed mailbox as evidence.
        if _host(domain):
            newer=repository.intake_newer(customer_id) if repository else conn.execute(
                """SELECT evidence_json FROM crm_customer_intake
                   WHERE customer_id=?
                     AND status IN ('research_appended','contact_added')
                   ORDER BY created_at DESC,id DESC LIMIT 20""",
                (customer_id,)
            ).fetchall()
            fresh_urls=[]
            for item in newer:
                try:
                    entries=json.loads(item["evidence_json"] or "[]")
                except (TypeError,ValueError):
                    continue
                if not isinstance(entries,list):
                    continue
                for raw in entries[:8]:
                    if not isinstance(raw,str):
                        continue
                    u=raw.strip()
                    if (PWR._official_page_address("https://"+domain+"/",u)
                            and urlparse(u).path not in ("","/")
                            and u not in fresh_urls):
                        fresh_urls.append(u)
            sites=list(dict.fromkeys(fresh_urls[:3]+sites))[:4]
    else:
        sites=_trusted_research_sites(customer)
        if customer.get("source_primary")=="Prospect Discovery":
            sites=[u for u in sites if _host(u)==_host(customer.get("domain"))]
        # Independently verified V2 official URL is a navigation hint,
        # not a contact assertion; re-fetch and re-check actual source text.
        if (customer.get('source_primary')=='Prospect Discovery'
                and allow_official_referral and official_page_hints):
            host=_host(customer.get('domain'))
            home='https://'+host+'/'
            hints=[u for raw in official_page_hints[:4]
                   if (u:=str(raw or '').strip()).startswith('https://')
                   and urlparse(u).path not in ('','/')
                   and _official_source_for_domain(u,customer.get('domain'))
                   and PWR._official_page_address(home,u)]
            sites=list(dict.fromkeys(hints[:2]+sites))[:3]
    if not sites:
        return {"ok": False, "status": "blocked", "reason": "missing_official_domain"}
    allowed_domains = {_host(x) for x in sites if _host(x)}
    products = [dict(r) for r in repository.products()] if repository else [
        dict(r) for r in conn.execute(
            "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code"
        ).fetchall()
    ]
    if request_only:
        return {"ok":True,"sites":sites,"products":products,
                "crawler_options":{"rescue_403":intake_research_only,"exact_official_hint":intake_research_only,
                    "max_pages":PWR.MAX_PAGES if intake_research_only else PWR.DEFAULT_MAX_PAGES,
                    **({"recovery_transport":True} if shared_transport_recovery else {})},
                "deep_official_channel_recovery":deep_official_channel_recovery,
                "rendered_official_recovery":rendered_official_recovery,
                "imported_mailbox_hints":_existing_unverified_company_mailboxes(conn,customer,repository=repository) if intake_research_only else []}
    fn = research_fn or (
        lambda site, catalog: PWR.research_website(
            site,catalog,rescue_403=intake_research_only,
            exact_official_hint=intake_research_only,
            max_pages=(PWR.MAX_PAGES if intake_research_only else PWR.DEFAULT_MAX_PAGES),
            **({"recovery_transport":True} if shared_transport_recovery else {})))
    created: list[dict] = []
    existing: list[dict] = []
    conflicts: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    evidence: list[dict] = []
    attempts: list[dict] = []
    official_findings: list[dict] = []
    statuses: list[str] = []
    websites: list[str] = []
    seen_contact_ids: set[str] = set()
    seen_existing_ids: set[str] = set()
    upgraded_historical_contacts: list[dict] = []
    provenance_recovered_contacts: list[dict] = []
    # Third-party Agent email addresses are SEARCH CLUES, not accepted evidence.
    # Never infer a mailbox from a name or domain.
    imported_mailbox_hints=(
        _existing_unverified_company_mailboxes(conn,customer,repository=repository)
        if intake_research_only else []
    )

    was_in_tx = (repository is not None) or bool(getattr(conn, "in_transaction", False))
    for site in sites:
        try:
            research = fn(site, products)
        except Exception as exc:
            attempts.append({"site": site, "status": "error", "error": str(exc)})
            errors.append({"url": site, "error": str(exc)})
            continue
        corroboration=None
        raw_official_emails=any(
            _email(item.get("email")) for item in
            (research.get("contacts") or []) if isinstance(item,dict))
        if imported_mailbox_hints or (deep_official_channel_recovery and
                (intake_research_only or
                 (customer.get('source_primary')=='Prospect Discovery'
                  and allow_official_referral))
                and not raw_official_emails):
            # First-party corporate channel discovery; even without a third
            # party email hint, search a few more linked/sitemap HTML pages.
            # Mocked test research never triggers live network calls.
            corroboration=PWR.confirm_published_mailbox_hints(
                research,imported_mailbox_hints,
                extra_pages=(4 if research_fn is None or isolated_transport is not None else 0),
                **({"fetcher":isolated_transport.html,"rendered_fetcher":isolated_transport.rendered} if isolated_transport is not None else {}),
                allow_any_published=True,
                allow_rendered=rendered_official_recovery)
            if corroboration["contacts"]:
                research["contacts"]=list(research.get("contacts") or [])+corroboration["contacts"]
                research["contact_research_status"]="general_contact_only"
            if corroboration["pages"]:
                research["pages"]=list(research.get("pages") or [])+corroboration["pages"]
            research.setdefault("errors",[]).extend(corroboration["errors"])
        status = str(research.get("contact_research_status") or "unknown")
        statuses.append(status)
        websites.append(str(research.get("website") or site))
        official_findings.append({
            "site":site,
            "company_type":research.get("company_type"),
            "product_matches":[{
                "product_code":x.get("product_code"),
                "match_type":x.get("match_type"),
                "evidence":(x.get("evidence") or [])[:2],
            } for x in (research.get("matches") or [])[:8]],
            "application_keywords":(research.get("application_keywords") or [])[:10],
            "application_page_excerpts":_application_page_excerpts(
                research,customer.get("domain") or site),
            "pages_read":len(research.get("pages") or []),
        })
        attempts.append({
            "site": site,
            "website": research.get("website"),
            "status": status,
            "errors": research.get("errors") or [],
            "mailbox_confirmation":({
                "hint_count":len(imported_mailbox_hints),
                "linked_html_checked":corroboration.get("checked_urls",[])[:4],
                "sitemap_html_checked":corroboration.get("sitemap_checked_urls",[])[:2],
                "rendered_html_checked":corroboration.get("rendered_checked_urls",[])[:1],
                "rendered_browser_errors":corroboration.get("rendered_errors",[])[:2],
                "published_company_mailboxes_found":len(corroboration.get("contacts") or []),
            } if corroboration is not None else None),
        })
        errors.extend(research.get("errors") or [])
        # An intake homepage may return HTTP 403 to the crawler while the
        # official www variant remains public. Only after an evidenced 403
        # and NO successfully extracted first-party page, try that one
        # alternate host. The existing same-domain and redirect checks
        # remain in force; user-supplied contact email is not trusted.
        if (intake_research_only and not evidence
                and not any(_official_evidence(research))
                and not site.startswith("www.")
                and site == domain
                and any("403" in str(x.get("error") or "")
                        for x in (research.get("errors") or []))):
            fallback="www."+domain
            if fallback not in sites:
                sites.append(fallback)
        for ev in _official_evidence(research):
            if ev["source_url"] not in {x["source_url"] for x in evidence}:
                evidence.append(ev)
        persisted = persist_candidates(
            conn, customer, research, allowed_domains=allowed_domains,
            allow_official_referral=allow_official_referral,repository=repository,
        )
        # Release implicit write lock between multi-site crawls so fetching the
        # next official URL never holds SQLite's single writer lock.
        if not was_in_tx and getattr(conn, "in_transaction", False):
            conn.commit()
        for row in persisted["created"]:
            if row["id"] not in seen_contact_ids:
                created.append(row); seen_contact_ids.add(row["id"])
        for row in persisted["existing"]:
            cid=str(row.get("contact_id") or "")
            if cid and cid not in seen_existing_ids:
                existing.append(row)
                seen_existing_ids.add(cid)
        upgraded_historical_contacts.extend(persisted["promoted"])
        provenance_recovered_contacts.extend(persisted["provenance_recovered"])
        conflicts.extend(persisted["conflicts"])
        skipped.extend(persisted["skipped"])
        # A suitable general inquiry address is a referral fallback, but
        # not a named purchasing contact. Continue through the owner's other
        # already trusted official sites before settling on a gateway.
        if any((row.get("name") and row.get("role_class") in _ACTIONABLE_ROLE_CLASSES)
               for row in created):
            break

    actionable_created = [x for x in created if _is_actionable_candidate(x) and any(x.get(k) for k in ("email","phone","whatsapp"))]
    actionable_existing = [
        x for x in existing
        if x.get("contact_id") and (repository.buyer(x["contact_id"]) if repository else conn.execute(
            "SELECT 1 FROM contacts WHERE id=? AND role_class IN ('采购','R&D','老板')",
            (x["contact_id"],),
        ).fetchone())
    ]
    def usable_existing(item):
        row=repository.contact(item.get("contact_id"),customer_id) if repository else conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(item.get("contact_id"),customer_id)).fetchone()
        return bool(row and PURPOSE.cold_referral_eligible(dict(row)))
    actionable_existing=[x for x in actionable_existing if usable_existing(x) and any(x.get(k) for k in ("email","phone","whatsapp"))]
    # Candidate != independently checked usable mailbox. New website contacts
    # are deliberately DNC/pending. Counting them as "research complete"
    # falsely exhausts the research queue with no commercial handoff.
    verified_existing = [
        x for x in existing if x.get("contact_id") and (repository.verified(x["contact_id"]) if repository else conn.execute(
            """SELECT 1 FROM contacts WHERE id=? AND verify_result='通过'
                 AND email_mx=1 AND is_do_not_send=0 AND verified_at IS NOT NULL
                 LIMIT 1""",(x["contact_id"],)).fetchone())
    ]
    if customer.get('source_primary')=='Prospect Discovery':
        # Old discovery MX-only homepage leads must not masquerade as an
        # independently evidenced, current procurement/contact finding.
        verified_existing=[
            x for x in verified_existing if conn.execute(
                """SELECT 1 FROM contacts WHERE id=?
                   AND source LIKE 'Agent官网研究:https://%'
                   LIMIT 1""",(x['contact_id'],)).fetchone()
        ]
    verified_existing=[x for x in verified_existing if usable_existing(x)]
    verified_buyer = [
        x for x in verified_existing if (repository.buyer(x["contact_id"]) if repository else conn.execute(
            "SELECT 1 FROM contacts WHERE id=? AND role_class IN ('采购','R&D','老板')",
            (x["contact_id"],)).fetchone())
    ]
    verified_official_contact_count=(
        len(verified_existing) if
        customer.get('source_primary')=='Prospect Discovery' else 0)
    # Real historical re-verification has already passed historical contact
    # restriction and current MX checks in persist_candidates.
    verified_count=len(verified_existing)+len(upgraded_historical_contacts)
    if verified_count:
        final_status = "verified_contact_found"
    elif actionable_created or actionable_existing:
        final_status = "contact_candidate_pending_verification"
    elif errors and not statuses:
        final_status = "needs_manual_review"
    elif any(x in {"contact_found", "general_contact_only"} for x in statuses):
        final_status = "non_actionable_contact_only"
    elif any(x == "needs_manual_review" for x in statuses):
        final_status = "needs_manual_review"
    else:
        final_status = "no_contact_found"

    # Bind each review candidate to its actual persisted same-customer record.
    routes={}
    for x in actionable_created+actionable_existing+verified_existing:
        cid=x.get("contact_id") or x.get("id")
        row=repository.contact(cid,customer_id) if repository else conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(cid,customer_id)).fetchone()
        if not row:continue
        row=dict(row);addr=str(row.get("email") or "").strip().lower()
        if not addr or addr!=str(x.get("email") or "").strip().lower():continue
        if not PURPOSE.cold_referral_eligible(row):continue
        if addr not in routes or PURPOSE.priority(row)<PURPOSE.priority(routes[addr]):
            routes[addr]=row
    return {
        "ok": True,
        "status": final_status,
        "websites": websites,
        "research_sites": sites,
        "attempts": attempts,
        "errors": errors,
        "official_evidence": evidence[:8],
        "official_findings": official_findings,
        "created_count": len(created),
        "actionable_created_count": len(actionable_created),
        "actionable_email_route_count":len(routes),
        "actionable_email_routes":[{"contact_id":r["id"],"email":r["email"]} for r in sorted(routes.values(),key=PURPOSE.priority)],
        "named_only_lead_count":sum(bool(x.get("name")) and not any(x.get(k) for k in ("email","phone","whatsapp")) for x in created),
        "existing_count": len(existing),
        "actionable_existing_count": len(actionable_existing),
        "verified_sendable_existing_count":len(verified_existing),
        "verified_official_contact_count":verified_official_contact_count,
        "verified_buyer_count":len(verified_buyer),
        "verified_contact_count":verified_count,
        "pending_research_candidate_count":len(actionable_created),
        "official_source_recovered_count":len(provenance_recovered_contacts),
        "official_source_recovered":provenance_recovered_contacts[:6],
        "verified_historical_contact_count":len(upgraded_historical_contacts),
        "verified_historical_contacts":upgraded_historical_contacts,
        "conflict_count": len(conflicts),
        "created": created,
        "existing": existing,
        "conflicts": conflicts,
        "skipped": skipped,
    }
