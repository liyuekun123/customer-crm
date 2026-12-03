"""Historical relationship intelligence for the Lanjing retained customer agent.

Only immutable Luoke customer evidence may establish an old referral. It does
not confer present-day recipient verification, mail consent, quote or send
authority on the independent Lanjing company.
"""
from __future__ import annotations
from contact_identity_policy import mailbox_kind

import re
import json
from typing import Any

_EMAIL = re.compile(r"(?i)\b[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}\b")
_REFERRAL = re.compile(
    r"(?:please\s+send\s+(?:an?\s+)?email\s+to\s+(?:these|the\s+following)|"
    r"send\s+(?:it|this|your\s+email)\s+to|"
    r"contact\s+(?:our|the)\s+(?:purchasing|procurement)\s+(?:team|department)|"
    r"请(?:发送至|发邮件给|发至)|"
    r"转介.{0,35}(?:采购|联系)|提供采购联系路[线徑径]|采购联系(?:邮箱|方式))",
    re.I,
)
_BUYER_ROLE = re.compile(r"purchas|procur|sourc|buyer|采购|供应商",re.I)
_GENERAL = re.compile(
    r"^(?:info|contact|mail|office|hello|enquir(?:y|ies)|sales|marketing|"
    r"support|service|general)@",re.I,
)
_IGNORABLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_REDUNDANT_REQUEST = re.compile(
    r"(?i)(?:right|correct|appropriate)\s+(?:person|contact|colleague)|"
    r"(?:point|direct|refer|forward|connect|introduce)\s+.{0,110}"
    r"(?:colleague|contact|person|purchasing|procurement|supplier|evaluat)|"
    r"(?:who|which)\s+.{0,70}(?:handles|responsible for)\s+"
    r"(?:purchasing|procurement|supplier|evaluat)"
)


def _addresses(value: str) -> list[str]:
    return sorted(set(x.lower() for x in _EMAIL.findall(
        _IGNORABLE.sub("",str(value or "")))))


def _company_host(domain: str) -> str:
    from urllib.parse import urlparse
    domain=str(domain or "").strip()
    return (urlparse(domain if "://" in domain else "https://"+domain
                    ).hostname or "").lower().removeprefix("www.")


def prior_reply_correspondents(history: dict, *, company_domain: str) -> list[dict]:
    """Already-replied individual contact leads from *actual inbound* evidence.

    Not a purchasing referral, not a current company employee verification,
    and never recipient consent for Lanjing. A retired combined card cannot
    override an individually retained contact with the same address.
    """
    domain=_company_host(company_domain)
    if not domain:
        return []
    individually_retained={}
    for c in history.get("contacts") or []:
        if c.get("legacy_is_do_not_send") or not c.get("name"):
            continue
        if ("combined" in str(c.get("role") or "").lower() or
                "/" in str(c["name"])):
            continue
        for addr in c.get("email_addresses") or []:
            addr=str(addr).strip().lower()
            if addr.rsplit("@",1)[-1]==domain and _EMAIL.fullmatch(addr):
                individually_retained[addr]=c
    routed={}
    for ev in history.get("evidence") or []:
        if ev.get("evidence_kind")!="customer_reply" or ev.get("direction") not in ("in","inbound"):
            continue
        ref=str(ev.get("evidence_id") or "")
        # Archived inbound mail has stronger provenance than a salesperson's
        # note or a synthetic summary of the same message.
        if ":inbound_email:" not in ref:
            continue
        summary=str(ev.get("summary") or "")
        # Discard quoted prior emails. Only the correspondent's current reply
        # and signature can establish that they personally wrote back.
        opening=re.split(r"(?im)^(?:from:|-----original message-----|de:)\s*",
                         summary,maxsplit=1)[0][:2000]
        for addr in _addresses(opening):
            contact=individually_retained.get(addr)
            if not contact:
                continue
            previous=routed.get(addr)
            when=str(ev.get("observed_at") or "")
            if previous and previous["observed_at"]>=when:
                continue
            routed[addr]={
                "email":addr, "name":str(contact["name"])[:100],
                "historical_role":str(contact.get("role") or "")[:150],
                "legacy_contact_id":str(contact.get("legacy_contact_id") or ""),
                "evidence_ref":ref, "observed_at":when,
                "current_verified":False, "send_authorized":False,
            }
    return sorted(routed.values(),key=lambda x:(x["observed_at"],x["email"]),reverse=True)


def preferred_replied_contact(conn, customer: dict, history: dict,
                              *, previous_contact: dict | None = None) -> dict:
    """Choose a proven respondent, before the old generic recipient.

    Reuse only a CRM contact whose *separate* email has passed the existing
    MX/approval/DNC rules. Recent inbound Luoke evidence establishes that
    this person replied, NOT that a Lanjing first-touch has already occurred.
    No extra contact is selected just because it was listed on a business card.

    A last-sent named correspondent is retained for same-thread followup.
    Switching from an unrelated generic/R&D inbox to a verified respondent
    requires the usual stage/time checks and an entirely new email thread.
    """
    company_id=str(customer.get("id") or "")
    host=_company_host(customer.get("domain") or "")
    responded=prior_reply_correspondents(history,company_domain=host)
    if not company_id or not responded:
        return {"contact":previous_contact, "changed":False,
                "reason":"no_actual_inbound_historical_correspondent"}
    mapped={item["email"]:item for item in responded}
    previous_email=str((previous_contact or {}).get("email") or "").lower()
    candidates=[]
    for raw in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? ORDER BY id",
            (company_id,)):
        row=dict(raw)
        email=str(row.get("email") or "").strip().lower()
        info=mapped.get(email)
        if not info:
            continue
        # Require an actual archived inbound reply and a separately
        # independently verified contact. A spoofed note cannot suffice.
        if not str(row.get("source") or "").startswith(
            "LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:"
        ):
            continue
        if (row.get("verify_result")!="通过"
            or row.get("email_mx")!=1
            or not row.get("verified_at")
            or row.get("is_do_not_send")):
            continue
        role=" ".join(str(row.get(x) or "") for x in ("role","role_class")).lower()
        identity_score=(
            0 if any(k in role for k in ("purchas","buyer","procur","commercial",
                                        "sourc","manag","coordinat","decision")) else
            1 if row.get("name") else 2
        )
        # A product-specific price request is more relevant for commercial
        # outreach than a generic informational or technical answer.
        engagement_score=2
        for ev in history.get("evidence") or []:
            if (ev.get("evidence_kind")!="customer_reply"
                    or ev.get("direction") not in ("in","inbound")
                    or str(info["evidence_ref"])!=str(ev.get("evidence_id"))):
                continue
            content=str(ev.get("summary") or "").lower()
            engagement_score=(
                0 if re.search(r"fob|best prices?|price quotation|please quote|"
                               r"send (?:us|them) (?:a )?quote|supplier pricing",
                               content) else
                1 if re.search(r"distributor|pricing|purchase|procure",content)
                  else 2
            )
            break
        candidates.append((engagement_score,identity_score,
                           -int(info["observed_at"][:4] or "0"),
                           info["email"],row,info))
    if not candidates:
        return {"contact":previous_contact,"changed":False,
                "reason":"past_repliers_not_independently_verified"}
    if previous_email in mapped and previous_email in {
            x[4]["email"].lower() for x in candidates}:
        return {"contact":previous_contact,"changed":False,
                "reason":"preserve_existing_named_correspondence"}
    candidates.sort(key=lambda item:item[:4])
    picked=candidates[0]
    return {"contact":picked[4],
            "changed":picked[4]["email"].lower()!=previous_email,
            "reason":"verified_actual_historical_reply",
            "source_ref":picked[5]["evidence_ref"],
            "other_correspondents":[x[4]["email"] for x in candidates[1:]]}


def redundant_contact_request(history: dict, *, company_domain: str,
                              recipient: str, draft_body: str) -> dict:
    """Reject a second 'who do I contact?' after real named replies.

    Technical dialogue in an explicitly nominated R&D thread is not blocked
    merely because earlier managers also wrote; only repeated referral asks.
    """
    respondents=prior_reply_correspondents(history,company_domain=company_domain)
    prior={r["email"] for r in respondents}
    address=str(recipient or "").strip().lower()
    copy=str(draft_body or "").split("------------------ Original Message",1)[0]
    repeated=bool(prior and address not in prior and
                  _REDUNDANT_REQUEST.search(copy))
    return {"blocked":repeated, "reason":(
        "历史已有客户本人回复过的指定联系人；不得向其他公共/研发邮箱"
        "重复索要采购或供应商审核联系人，须先核验旧联系人现任身份和限制"
        if repeated else None),
        "existing_correspondents":respondents, "sent":False}


def superseded_combined_card_restriction(history: dict, restriction: dict,
                                         address: str) -> bool:
    """Recognize retired *record* suppression, never a customer opt-out.

    Only an exact archive annotation ('legacy combined contact; use ...'),
    its retired grouped record, a separately retained individual email,
    and an authenticated inbound reply together identify a duplicate-card
    cleanup hold. Other hard/complaint/unsubscribe blocks remain in force.
    """
    email=str(address or "").strip().lower()
    if (restriction.get("category")!="legacy_do_not_send"
            or restriction.get("channel")!="email"
            or restriction.get("severity")!="hard_block"
            or str(restriction.get("address") or "").strip().lower()!=email
            or not str(restriction.get("reason") or "").lower().startswith(
                "legacy combined contact; use ")):
        return False
    origin=str(restriction.get("legacy_contact_id") or "")
    grouped=next((c for c in history.get("contacts") or []
                  if str(c.get("legacy_contact_id") or "")==origin),None)
    if (not grouped or not grouped.get("legacy_is_do_not_send")
            or "combined" not in str(grouped.get("role") or "").lower()
            or email not in [str(x).lower() for x in grouped.get("email_addresses") or []]):
        return False
    host=email.rsplit("@",1)[-1]
    return any(x["email"]==email for x in
               prior_reply_correspondents(history,company_domain=host))


def stage_reply_correspondents(conn, customer: dict, history: dict,
                               *, limit: int = 8) -> dict:
    """Stage real past respondents as DNC verification candidates only."""
    from db import IdGen
    import services as SV
    from lanjing_historical_contact_sync_service import TEMP_HOLD
    made=0
    for info in prior_reply_correspondents(
            history,company_domain=customer.get("domain") or "")[:max(0,min(int(limit),8))]:
        addr=info["email"]
        if conn.execute(
            "SELECT 1 FROM contacts WHERE customer_id=? AND lower(email)=?",
            (customer["id"],addr),
        ).fetchone():
            continue
        if conn.execute(
            """SELECT 1 FROM contacts c JOIN customers x ON x.id=c.customer_id
               WHERE lower(c.email)=? AND c.customer_id<>?
                 AND COALESCE(x.merged_into,'')='' LIMIT 1""",
            (addr,customer["id"]),
        ).fetchone():
            continue
        cid=IdGen(conn,"contacts","CON").next()
        conn.execute(
            """INSERT INTO contacts(
                id,customer_id,name,role,email,email_type,source,
                verify_result,verify_note,is_do_not_send,is_primary,
                is_fallback,notes)
               VALUES(?,?,?,?,?,'named',?,'待核验',?,1,0,0,?)""",
            (cid,customer["id"],info["name"],info["historical_role"],
             addr,"LUOKE_REPLIED_CONTACT:"+info["evidence_ref"],
             TEMP_HOLD,
             "【洛可历史客户实际回复】"+info["evidence_ref"]+
             "；原独立联系人 "+info["legacy_contact_id"]+
             "；不代表澜晶已建立关系或当前发信授权"),
        )
        SV.log_change(conn,"contacts",cid,"created",None,"待核验",
                      reason="复用旧历史真实回信，建立新的禁发核验候选，不发送",
                      actor="lanjing_retained_relationship_agent")
        made+=1
    return {"staged":made,"sent":False,"approved":False}


def explicit_referral(history: dict, *, company_domain: str = "") -> dict:
    """Require a REAL inbound customer referral with exact published addresses.

    Do not infer purchase consent from product mentions or a staff title. The
    inbound message and archive contact ledger are separate evidence sources.
    """
    host=_company_host(company_domain)
    target: dict[str, dict] = {}
    for ev in history.get("evidence") or []:
        if (ev.get("evidence_kind")!="customer_reply"
                or ev.get("direction") not in ("in","inbound")):
            continue
        summary=str(ev.get("summary") or "")
        if not _REFERRAL.search(summary):
            continue
        for addr in _addresses(summary):
            if host and addr.rsplit("@",1)[1]!=host:
                continue
            item=target.setdefault(addr,{"email":addr,"evidence_refs":[],
                "observed_at":str(ev.get("observed_at") or "")})
            ref=str(ev.get("evidence_id") or
                    "LUOKE:"+str(ev.get("legacy_record_id") or ""))
            if ref not in item["evidence_refs"]:
                item["evidence_refs"].append(ref)
            item["observed_at"]=max(item["observed_at"],
                                    str(ev.get("observed_at") or ""))

    if not target:
        return {"known":False,"targets":[],"has_buyer_route":False}

    for contact in history.get("contacts") or []:
        role=str(contact.get("role") or "")
        name=str(contact.get("name") or "")
        for addr in contact.get("email_addresses") or []:
            addr=addr.lower()
            if addr not in target:continue
            if _BUYER_ROLE.search(role):
                target[addr]["buyer_route"]=True
                if not target[addr].get("name") and name and not any(
                    t in name for t in ("；"," / ", " /", "，")
                ):
                    target[addr]["name"]=name[:100]
                target[addr]["historical_role"]=role[:160]
            target[addr].setdefault("legacy_contact_refs",[]).append(
                str(contact.get("legacy_contact_id") or ""))

    for item in target.values():
        item["is_general"]=bool(_GENERAL.match(item["email"]))
        item["buyer_route"]=bool(item.get("buyer_route") or
            item["email"].split("@")[0] in
            {"purchasing","purchase","procurement","sourcing",
             "buyer","fornitori","compras","achats","einkauf"})
        item["historically_restricted"]=any(
            r.get("severity") in ("hard_block","manual_review_hold")
            and (r.get("channel")=="all" or
                 str(r.get("address") or "").lower()==item["email"])
            for r in history.get("restrictions") or [])

    routes=sorted(target.values(),key=lambda r:(
        not r["buyer_route"],r["is_general"],r["email"]))
    return {
        "known":True,
        "targets":routes[:12],
        "has_buyer_route":any(r["buyer_route"] for r in routes),
        "requires_fresh_recipient_authorization":True,
    }


def recipient_block(history:dict, *, company_domain:str, to_addr:str) -> str|None:
    """Block a *new* first-touch that discards an explicitly supplied route."""
    route=explicit_referral(history,company_domain=company_domain)
    if not route["known"]:return None
    addresses=set(_addresses(to_addr))
    permitted={r["email"] for r in route["targets"]}
    if not addresses or not addresses.issubset(permitted):
        return ("历史客户已明确转介采购联系人/部门；不能退回通用邮箱再次索要"
                "联系人。须先核对历史转介邮箱的当前资格、禁发及独立主体。")
    return None


def relationship_routes(conn, customer:dict, history:dict, *, repository=None) -> dict:
    """Consolidate *both* companies' contact intelligence before outreach.

    A historical contact is a verification candidate, never current mail
    permission. A verified Lanjing purchasing contact can supersede a prior
    Luoke referral, but an unverified legacy buyer remains higher research
    priority than an unrelated public company inbox.
    """
    cid=str(customer.get("id") or "")
    host=_company_host(customer.get("domain") or "")
    if conn is not None and hasattr(conn,"execute") and cid:
        # One indexed directory read replaces repeated cross-company contact
        # enumeration after autonomous backfill. Safety-sensitive contact
        # flags are checked against current rows by DIRECTORY.load().
        import lanjing_unified_contact_directory as DIRECTORY
        snapshot=DIRECTORY.load(conn,cid,repository=repository)
        if snapshot is not None:
            ranked=[]
            for r in snapshot["contacts"]:
                score=int(r["role_score"])
                if score<65:continue
                ready=bool(r["eligible_for_lanjing"])
                level=(0 if ready and score>=100 else
                       1 if score>=90 else 2 if score>=65 else 3)
                ranked.append({
                    "email":r["email"],"name":r["name"],"role":r["role"],
                    "origin":"unified_cross_company_directory",
                    "level":level,"ready":ready,
                    "restricted":bool(r["effective_do_not_send"]),
                    "buyer_route":True,
                    "contact_id":r["current_contact_id"],
                    "evidence_refs":json.loads(r["provenance_json"]),
                })
            ranked.sort(key=lambda x:(x["level"],not x["ready"],x["email"]))
            return {
                "has_buyer_path":bool(ranked),
                "best":ranked[0] if ranked else None,
                "routes":ranked[:15],
                "explicit_referral":any(
                    json.loads(r["explicit_referral_refs_json"])
                    for r in snapshot["contacts"]),
                "next_action":("use_verified_lanjing_buyer"
                    if ranked and ranked[0]["ready"] else
                    "verify_named_buyer_or_prior_referral" if ranked else
                    "research_official_named_then_gateway"),
                "unified_directory":True,
            }
    referral=explicit_referral(history,company_domain=host)
    candidates={}
    for item in referral["targets"]:
        candidates[item["email"]]={
            "email":item["email"],"origin":"luoke_customer_explicit_referral",
            "level":2,"ready":False,"restricted":item["historically_restricted"],
            "buyer_route":item["buyer_route"],"evidence_refs":item["evidence_refs"],
            "name":item.get("name"),"role":item.get("historical_role"),
        }
    for item in history.get("contacts") or []:
        role=str(item.get("role") or "")
        name=str(item.get("name") or "")
        # Only an explicitly recorded procurement function is a strong
        # historical lead. Other contact-card titles are NOT enough.
        if not _BUYER_ROLE.search(role):
            continue
        for addr in item.get("email_addresses") or []:
            addr=str(addr).strip().lower()
            if (not _EMAIL.fullmatch(addr)
                    or (host and addr.rsplit("@",1)[-1]!=host)
                    or _GENERAL.match(addr)):
                continue
            candidates.setdefault(addr,{
                "email":addr,"origin":"luoke_archived_buyer_card",
                "level":3,"ready":False,"buyer_route":True,
                "name":name[:100],"role":role[:160],
                "restricted":bool(item.get("legacy_is_do_not_send") or any(
                    r.get("severity") in ("hard_block","manual_review_hold")
                    and (r.get("channel")=="all" or
                         str(r.get("address") or "").lower()==addr)
                    for r in history.get("restrictions") or [])),
                "evidence_refs":["LUOKE:contact:"+str(
                    item.get("legacy_contact_id") or "")],
            })
    if conn is not None and cid:
        for item in (repository.directory_contacts(cid) if repository is not None else conn.execute(
                "SELECT * FROM contacts WHERE customer_id=? ORDER BY id",
                (cid,))):
            c=dict(item)
            addr=str(c.get("email") or "").strip().lower()
            if (not _EMAIL.fullmatch(addr) or
                    (host and addr.rsplit("@",1)[-1]!=host)):
                continue
            role=" ".join(str(c.get(k) or "") for k in
                          ("role","role_class"))
            # Do not promote general info/sales mailboxes to purchasing merely
            # because the field was set by an old import.
            is_buyer=bool(_BUYER_ROLE.search(role) and
                          not _GENERAL.match(addr))
            valid=bool(c.get("verify_result")=="通过"
                       and c.get("email_mx")==1
                       and c.get("verified_at")
                       and not c.get("is_do_not_send"))
            # A current, verified named buyer is the strongest identity.
            if valid and is_buyer and (
                    c.get("name") or addr.startswith((
                        "purchase@","purchasing@","procurement@",
                        "sourcing@","buyer@"))):
                candidates[addr]={
                    "email":addr,"origin":"lanjing_verified_buyer",
                    "level":0,"ready":True,"restricted":False,
                    "buyer_route":True,"name":c.get("name"),
                    "role":role[:160],
                    "evidence_refs":[str(c.get("source") or "")],
                    "contact_id":c["id"],
                }
            elif is_buyer and addr not in candidates:
                candidates[addr]={
                    "email":addr,"origin":"lanjing_buyer_candidate",
                    "level":1,"ready":valid,"restricted":bool(
                        c.get("is_do_not_send")),"buyer_route":True,
                    "name":c.get("name"),"role":role[:160],
                    "evidence_refs":[str(c.get("source") or "")],
                    "contact_id":c["id"],
                }
    ranked=sorted(candidates.values(),key=lambda x:(
        x["level"],not x["ready"],x["email"]))
    return {
        "has_buyer_path":bool(ranked),
        "best":ranked[0] if ranked else None,
        "routes":ranked[:15],
        "explicit_referral":referral["known"],
        "next_action":(
            "use_verified_lanjing_buyer" if ranked and ranked[0]["ready"] else
            "verify_named_buyer_or_prior_referral" if ranked else
            "research_official_named_then_gateway"),
    }


def relationship_first_touch_block(conn,customer:dict,history:dict,
                                   address:str,*,repository=None) -> str|None:
    """All retained first-touch paths use the same contact-choice preflight."""
    recipient=str(address or "").strip().lower()
    # An actual named inbound correspondent who passed the independent
    # Lanjing CRM contact gates is already a meaningful business contact.
    # Do not downgrade them merely because a legacy generic R&D/department
    # directory also has a higher inferred role score.
    replied=prior_reply_correspondents(
        history,company_domain=customer.get("domain") or "")
    replied_emails={r["email"] for r in replied}
    if replied_emails:
        if recipient in replied_emails:
            contact=(repository.directory_recipient(customer.get("id"),recipient) if repository is not None else conn.execute(
                """SELECT * FROM contacts WHERE customer_id=?
                   AND lower(trim(email))=? LIMIT 1""",
                (customer.get("id"),recipient),
            ).fetchone())
            c=dict(contact) if contact else {}
            if (c.get("verify_result")=="通过"
                    and c.get("email_mx")==1
                    and c.get("verified_at")
                    and not c.get("is_do_not_send")
                    and str(c.get("source") or "").startswith(
                        "LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:")):
                return None
        else:
            # Explicitly established business dialogue outranks a new
            # request to an unrelated company gateway. Technical evaluation
            # mail that does NOT re-ask for contacts remains distinguishable
            # through redundant_contact_request at the draft gate.
            if _GENERAL.match(recipient) or (
                    recipient.startswith(("research","rd","laboratory","info",
                                          "contact","sales","marketing"))):
                return ("洛可历史已有真实回复的具名业务联系人，"
                        "应优先利用其单独邮箱和现有业务需求；"
                        "禁止自动向公共/研发邮箱重新询问联系人。")
    routes=relationship_routes(conn,customer,history,repository=repository)
    best=routes["best"]
    if best and best["ready"]:
        # Another genuinely verified active Lanjing purchasing colleague is
        # acceptable; generic mailboxes are not.
        other=next((r for r in routes["routes"] if
                    r["email"]==recipient and r["ready"]
                    and not r["restricted"]),None)
        if other:return None
        return ("已存在澜晶核验通过的采购联系人，禁止忽略该成果"
                "而改向通用邮箱从头索要联系人。")
    reason=recipient_block(history,company_domain=customer.get("domain") or "",
                           to_addr=address)
    if reason:return reason
    if best and recipient not in {r["email"] for r in routes["routes"]}:
        return ("洛可或澜晶档案已有采购负责人/部门联系路线，"
                "须先核查原联系人身份、禁联、MX 及实际往来；"
                "不得无故从通用邮箱重新找人。")
    if best and best.get("restricted") and recipient!=best["email"]:
        return ("历史采购联系路径存在限制，禁止绕过限制改用其他邮箱；"
                "需先复核旧限制及已获得的采购线索。")
    return None


def stage_explicit_referral_candidates(conn,customer:dict,history:dict,*,limit=4)->dict:
    """Give the CRM named referral memory without ever unlocking old DNC.

    Existing IDs are reused; immutable archived contacts are not send consent.
    This routine is invoked ONLY by the autonomous Lanjing worker and does
    not approve, schedule, send, or modify historical source evidence.
    """
    from db import IdGen,now_str
    import services as SV
    route=explicit_referral(history,company_domain=customer.get("domain") or "")
    if not route["known"]:
        return {"created":0,"existing":0,"restricted":0,"sent":False}
    made=0;existing=0;restricted=0
    for info in route["targets"][:max(0,min(int(limit),8))]:
        email=info["email"]
        found=conn.execute(
            "SELECT id FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
            (customer["id"],email)).fetchone()
        if found:
            existing+=1
            continue
        # A company email already assigned to another active customer
        # requires a human to resolve corporate identity, never auto-copy.
        conflict=conn.execute(
            """SELECT 1 FROM contacts t JOIN customers c ON c.id=t.customer_id
               WHERE lower(trim(t.email))=? AND t.customer_id<>?
                 AND COALESCE(c.merged_into,'')='' LIMIT 1""",
            (email,customer["id"])).fetchone()
        if conflict:continue
        flagged=bool(info.get("historically_restricted"))
        cid=IdGen(conn,"contacts","CON").next()
        note=("【洛可明确转介联系路径】历史客户真实回复指定邮箱；"
              "属于原洛可关系，不代表澜晶已联系或被授权发送。"
              "禁止重复向 info/mail/sales 公共邮箱索要采购人员。\n"
              "证据："+", ".join(info["evidence_refs"][:4])+
              "；原档案角色："+str(info.get("historical_role") or "待确认")[:150]+
              ("；历史硬限制待复核，严禁自动解禁。" if flagged else
               "；当前公司 MX、现任身份和联系限制待独立核验。"))
        conn.execute(
            """INSERT INTO contacts(
                id,customer_id,name,role,role_class,email,email_type,
                source,verify_result,verify_note,is_do_not_send,
                is_primary,is_fallback,notes)
               VALUES(?,?,?,?,?,?,?,
                      ?,'待核验',?,1,0,0,?)""",
            (cid,customer["id"],info.get("name"),
             info.get("historical_role") or "历史采购转介候选",
             "采购" if info.get("buyer_route") and info.get("name") else None,
             email,mailbox_kind(email,info.get("name")),
             "LUOKE_REFERRAL_EVIDENCE:"+info["evidence_refs"][0],
             "历史客户明确转介候选；当前禁发／人工和MX核验前禁止发送",
             note))
        SV.log_change(conn,"contacts",cid,"created",None,"待核验",
                      reason="客户历史真实回复明确采购转介；仅同步禁发候选",
                      actor="lanjing_retained_referral_intelligence")
        made+=1
        restricted+=int(flagged)
    if made:conn.commit()
    return {"created":made,"existing":existing,"restricted":restricted,
            "sent":False,"approved":False}


def quarantine_redundant_first_touches(conn, *, limit=20) -> dict:
    """HOLD only unapproved, stale generic-review drafts, never any scheduled mail."""
    import lanjing_initial_outreach_service as FIRST
    from db import now_str
    import services as SV
    FIRST._scope(conn)
    items=[]
    rows=conn.execute(
        """SELECT e.id,e.customer_id,e.to_addr,e.content_hash
             FROM email_outbox e JOIN tasks t ON t.id=e.task_id
             JOIN lanjing_history_links l ON l.lanjing_customer_id=e.customer_id
            WHERE e.status IN ('draft','awaiting_approval')
              AND e.approval_status!='approved'
              AND e.review_held_at IS NULL AND t.task_type='first_touch'
            ORDER BY e.id LIMIT ?""",
        (max(0,min(int(limit),100)),),
    ).fetchall()
    for row in rows:
        try:
            customer,history=FIRST._facts(conn,row["customer_id"])
            blocked=relationship_first_touch_block(
                conn,customer,history,row["to_addr"])
            if not blocked:continue
            stamp=now_str()
            changed=conn.execute(
                """UPDATE email_outbox SET review_held_at=?,updated_at=?
                   WHERE id=? AND content_hash=? AND review_held_at IS NULL
                     AND status IN ('draft','awaiting_approval')
                     AND approval_status!='approved'""",
                (stamp,stamp,row["id"],row["content_hash"]),
            ).rowcount
            if changed:
                SV.log_change(
                    conn,"email_outbox",row["id"],"review_held_at",None,stamp,
                    reason="历史客户已正式转介采购渠道，禁止旧通用邮箱重新求转介；"
                           "仅挂起待审稿，等待核验原采购联系路线，未修改正文/发送/排程",
                    actor="lanjing_retained_relationship_agent")
                # Restore the missing referred buyer/supplier contacts as
                # DNC historical candidates, even if the wrong generic
                # outbox was already composed earlier. Never claim current
                # procurement authorization from a Luoke conversation.
                staged=stage_explicit_referral_candidates(
                    conn,customer,history,limit=6)
                conn.execute(
                    """UPDATE tasks SET processing_state='needs_human',
                       action='核对历史明确转介的采购联系人和旧联系限制',
                       updated_at=?,note=note||?
                       WHERE id=(SELECT task_id FROM email_outbox WHERE id=?)
                         AND status='open' AND task_type='first_touch'""",
                    (stamp,"\nCRM历史关系审计：原邮件错误地重新索要已给出的采购"
                     "联系人，已挂起；核验历史转介、独立MX和旧禁发原因后再经新AI稿审批。",
                     row["id"]))
                conn.commit()
                items.append({"id":row["id"],"customer_id":row["customer_id"],
                              "status":"held_historical_referral_conflict",
                              "referrals_staged":staged["created"]})
        except Exception:
            conn.rollback()
            continue
    return {"ok":True,"held":len(items),"items":items,
            "scheduled_changed":False,"approved_changed":False,"sent":False}


def quarantine_redundant_followups(conn, *, limit=25) -> dict:
    """Hold only untouched, unapproved requests for already known contacts."""
    import lanjing_initial_outreach_service as FIRST
    import email_outbox_service as OUTBOX
    from db import now_str
    import services as SV
    FIRST._scope(conn)
    held=[]
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e
           JOIN tasks t ON t.id=e.task_id
           JOIN lanjing_history_links l ON l.lanjing_customer_id=e.customer_id
           WHERE t.task_type='lanjing_development_followup'
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.approved_at IS NULL AND e.scheduled_at IS NULL
             AND e.sent_at IS NULL AND e.review_held_at IS NULL
           ORDER BY e.created_at,e.id LIMIT ?""",
        (max(1,min(int(limit),100)),),
    ).fetchall()
    for raw in rows:
        draft=dict(raw)
        if not draft.get("content_hash") or (
            OUTBOX.compute_content_hash(draft)!=draft["content_hash"]
        ):
            continue
        try:
            customer,history=FIRST._facts(conn,draft["customer_id"])
            conflict=redundant_contact_request(
                history,company_domain=customer.get("domain") or "",
                recipient=draft["to_addr"],draft_body=draft["body_text"])
        except Exception:
            continue
        if not conflict["blocked"]:
            continue
        stamp=now_str()
        updated=conn.execute(
            """UPDATE email_outbox SET review_held_at=?,updated_at=?
               WHERE id=? AND content_hash=?
                 AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND scheduled_at IS NULL
                 AND sent_at IS NULL AND review_held_at IS NULL""",
            (stamp,stamp,draft["id"],draft["content_hash"]),
        ).rowcount
        if not updated:
            continue
        SV.log_change(
            conn,"email_outbox",draft["id"],"review_held_at",None,stamp,
            reason=conflict["reason"]+"；仅挂起未审批邮件，原记录保留",
            actor="lanjing_retained_relationship_agent")
        staged=stage_reply_correspondents(conn,customer,history,limit=6)
        conn.execute(
            """UPDATE tasks SET processing_state='needs_human',
               action='核验历史真实回复联系人并准备新收件人的独立待审批草稿',
               updated_at=?,note=note||?
               WHERE id=? AND status='open'
                 AND task_type='lanjing_development_followup'""",
            (stamp,"\n旧真实回复联系人应优先核验；不得重复向公共或研发邮箱索要转介。"
             "核实人员现任身份、联系方式、旧合并名片禁用原因后再正常审批。",
             draft["task_id"]),
        )
        conn.commit()
        held.append({"id":draft["id"],"customer_id":draft["customer_id"],
                     "candidates_staged":staged["staged"]})
    return {"held":len(held),"items":held,"sent":False,"approved":False}


def provider_history_pack(history:dict, *, company_domain:str) -> dict:
    """Pass relevant REAL source ledger and profile to Provider, not bare tags."""
    route=explicit_referral(history,company_domain=company_domain)
    ordered=sorted(history.get("evidence") or [],
                   key=lambda v:str(v.get("observed_at") or ""),reverse=True)
    timeline=[]
    profile=""
    for item in ordered:
        kind=str(item.get("evidence_kind") or "")
        if kind=="company_profile":
            profile=str(item.get("summary") or "")
            continue
        if kind not in ("customer_reply","luoke_sales_event",
                        "luoke_quote_reference_only","legacy_customer_notes"):
            continue
        timeline.append({
            "evidence_ref":item.get("evidence_id"),
            "date":item.get("observed_at"),
            "kind":kind,"direction":item.get("direction"),
            "summary":str(item.get("summary") or ""),
            "product_codes":(item.get("product_codes") or []),
        })
    return {
        "historical_company":"LUOKE","current_company":"LANJING",
        "full_source_ledger":history,
        "archive_contact_ledger":[{
            "legacy_contact_id":c.get("legacy_contact_id"),
            "name":str(c.get("name") or ""),
            "role":str(c.get("role") or ""),
            "email_addresses":(c.get("email_addresses") or []),
        } for c in (history.get("contacts") or [])],
        "explicit_customer_referral":route,
        "actual_named_reply_correspondents":prior_reply_correspondents(
            history,company_domain=company_domain),
        "chronological_events_most_recent_first":timeline,
        "archived_company_background":profile,
        "restriction_summary":[{
            "evidence_ref":r.get("evidence_ref"),
            "channel":r.get("channel"),"address":r.get("address"),
            "severity":r.get("severity"),
        } for r in (history.get("restrictions") or [])],
        "boundary":(
            "These facts belong ONLY to the former Luoke company and "
            "establish no Lanjing correspondence, supplier consent, current "
            "employment, MX validity or price. Never re-ask for a purchasing "
            "referral already explicitly completed. If its recipients are "
            "restricted, STOP for verification; do not divert to a generic "
            "mailbox to get around the historical restriction. Recent named "
            "actual replies are stronger contact-routing evidence than an "
            "unsolicited public/R&D mailbox. Use the CRM-approved recipient, "
            "do not ask for an already-known contact. Do not claim that "
            "Luoke's historical prices are current Lanjing offers."
        ),
    }


def provider_incremental_evidence(history:dict,packed:dict,*,limit=16)->list:
    """Keep evidence not already transmitted in the complete history pack.

    The full relationship timeline and buyer referrals remain untouched.
    The separate 'evidence' field should carry only OTHER material, not
    repeat the same 16 historical messages at extra Provider token cost.
    """
    covered={str(x.get("evidence_ref") or "") for x in
             packed.get("chronological_events_most_recent_first") or []}
    for row in (packed.get("explicit_customer_referral") or {}).get("targets") or []:
        covered.update(str(x) for x in row.get("evidence_refs") or [])
    out=[]
    for item in history.get("evidence") or []:
        ref=str(item.get("evidence_id") or "")
        if ref and ref in covered:continue
        if item.get("evidence_kind")=="company_profile" and packed.get(
                "archived_company_background"):
            continue
        out.append(item)
        if len(out)>=max(0,min(int(limit),24)):break
    return out
