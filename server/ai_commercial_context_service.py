"""Layer 1 CRM read-only facts adapter + portable JSON contract projector.

Only this adapter knows the CRM SQLite schema. No Provider calls, approval,
draft writes, sending, web searches or session auth; caller must already
authorize customer/owner and channel. Reuse the pure contract via other
system-specific authorized adapters rather than exposing CRM SQL.
"""
from __future__ import annotations
import json
import re
from typing import Any
import ai_commercial_contracts as C
import ai_mailbox_history_scope as MAIL_HISTORY

def _rows(conn, sql, args=(), *, limit=None):
    try:
        rows=conn.execute(sql,args).fetchall()
        values=[dict(x) for x in rows]
        return values[:limit] if limit else values
    except Exception:
        # Optional legacy sources may not be installed in a test/customer DB.
        return []

def _one(conn,sql,args=()):
    rows=_rows(conn,sql,args,limit=1)
    return rows[0] if rows else None

def _array(raw):
    if isinstance(raw,list):return raw
    try:
        result=json.loads(raw or "[]")
        return result if isinstance(result,list) else []
    except (TypeError,ValueError):return []

def _ref(kind,row,key="id"):
    return f"{kind}:{row.get(key) or 'unknown'}"

def _claim(k,v,kind,source_type,source_ref,observed_at="",verified="unverified",
           subject_entity_id=None,source_url=None,max_chars=1100):
    value=str(v or "").strip()
    # Research/profile clues may be bounded, but a verified buyer's exact
    # message is a business instruction (grades, volumes, terms, attachments).
    # Never silently lose the tail of an authenticated customer reply.
    projected=value if max_chars is None else value[:max_chars]
    return C.Evidence(k,projected,kind,source_type,source_ref,
                      str(observed_at or ""),verified,
                      subject_entity_id=subject_entity_id,
                      source_url=source_url) if value else None

def _stage(stage):
    if stage not in C.VALID_STAGES:raise ValueError("unsupported stage")
    return stage

def _dedupe_evidence(items):
    seen=set();out=[]
    for evidence in items:
        if not evidence:continue
        key=(evidence.claim_key,evidence.claim_value,
             evidence.source_ref,evidence.statement_kind)
        if key in seen:continue
        seen.add(key);out.append(evidence)
    return out[:300]

def build(conn,customer_id:str, *, contact_id:str|None=None,
          owner_user_id:str, stage:str="first_touch",channel:str="email",
          as_of:str, policy_version:str="commercial-conversion-positioning-v6",
          catalogue_limit:int=300,repository=None)->C.CommercialContextV1:
    if not owner_user_id:raise ValueError("owner identity is required")
    import ai_evidence_provenance as SOURCES
    if repository is not None and repository.conn is not conn:raise ValueError("Context connection mismatch")
    rows=repository.rows if repository else lambda sql,args=():_rows(conn,sql,args)
    one=lambda sql,args=():next(iter(rows(sql,args)),None)
    customer=one("SELECT * FROM customers WHERE id=?",(customer_id,))
    if not customer:raise ValueError("unknown customer")
    actual_owner=str(customer.get("owner_user_id") or "").strip()
    if not actual_owner or actual_owner!=owner_user_id:
        raise PermissionError("customer has no verified assignment to actor")
    contacts=rows("SELECT * FROM contacts WHERE customer_id=? "
                        "ORDER BY id LIMIT 30",(customer_id,))
    contacts.sort(key=lambda r:(not bool(r.get("is_primary")),str(r.get("id"))))
    # An absent explicit contact ID never silently upgrades a generic
    # recipient to the first CRM person on file.
    recipient=next((r for r in contacts if r["id"]==contact_id),None) if contact_id else None
    if contact_id and not recipient:raise ValueError("contact not linked to customer")
    recipient=recipient or {}
    intake=rows("SELECT * FROM crm_customer_intake WHERE customer_id=? "
                      "ORDER BY created_at DESC LIMIT 20",(customer_id,))
    # Do not use an external Agent intake attached to the WRONG legal
    # company/domain, nor contact-only patches masquerading as buyer facts.
    intake=[x for x in intake
        if SOURCES.intake_bound_to_customer(x,customer)
        and x.get("status") not in ("contact_added","contact_updated",
                                    "contact_merged")]
    intake=intake[:10]
    card=rows("SELECT * FROM crm_card_application_evidence WHERE customer_id=? "
                    "ORDER BY confirmed_at DESC LIMIT 25",(customer_id,))
    sent=[] if repository else rows("SELECT id,contact_id,to_addr,subject,body_text,sent_at,"
                    "smtp_message_id,in_reply_to,references_json FROM email_outbox "
                    "WHERE customer_id=? AND sent_at IS NOT NULL "
                    "ORDER BY sent_at DESC LIMIT 8",
               (customer_id,))
    inbound=[] if repository else rows("SELECT * FROM email_inbound "
                       "WHERE customer_id=? AND match_status IN ('matched','applied') "
                       "ORDER BY received_at_bj DESC LIMIT 8",(customer_id,))
    # In a real employee schema, never borrow mail from another person's
    # mailbox. Recover only independently proven legacy Alex 4192 history.
    scoped=MAIL_HISTORY.scoped_history(
        conn,customer_id,owner_user_id,
        MAIL_HISTORY.owner_account(conn,customer_id,owner_user_id,repository=repository),repository=repository)
    if scoped is not None:
        sent=[{k:s.get(k) for k in (
            "id","contact_id","to_addr","subject","body_text","sent_at",
            "smtp_message_id","in_reply_to","references_json")}
            for s in scoped["sent"][:8]]
        inbound=scoped["inbound"][:8]
    opps=rows("SELECT id,stage,application,product_codes_json,demand_summary,"
                     "commercial_context,updated_at FROM sales_opportunities "
                     "WHERE customer_id=? ORDER BY updated_at DESC LIMIT 6",
               (customer_id,))
    quotes=rows("SELECT id,product_code,qty,price,currency,term,incoterm,"
                       "valid_until,created_at FROM quotes WHERE customer_id=? "
                       "ORDER BY created_at DESC LIMIT 8",(customer_id,))
    if scoped is not None:
        # A quotation is a SENT offer only if its event belongs to a
        # provenance-checked outbox; unbound/other-employee quotes stay out.
        sent_events=[s.get("crm_event_id") for s in scoped["sent"]
                     if s.get("crm_event_id")]
        if sent_events:
            markers=",".join("?" for _ in sent_events)
            verified_quote_ids=repository.quote_ids(customer_id,sent_events) if repository else {r[0] for r in conn.execute(
                "SELECT id FROM quotes WHERE customer_id=? AND event_id IN ("
                +markers+")",(customer_id,*sent_events))}
            quotes=[q for q in quotes if q["id"] in verified_quote_ids]
        else:
            quotes=[]
    official_jobs=rows(
       "SELECT id,result_json,updated_at FROM crm_intake_research_jobs "
       "WHERE customer_id=? AND status='done' "
       "ORDER BY updated_at DESC LIMIT 2",(customer_id,))
    import ai_product_master_service as MASTER
    # Resolve canonical grade and established aliases ONCE. In particular,
    # BP-12 owns UV-531; its discovery row can legitimately be UV-531 even
    # when the canonical product row is BP-12.
    catalogue=MASTER.load(conn,limit=int(catalogue_limit),repository=repository)
    evidence=[
        _claim("crm_company_identity",customer.get("name"),"hypothesis",
               "crm_customer",_ref("customers",customer),"","internal_record",
               subject_entity_id=customer_id),
        _claim("crm_company_classification",customer.get("customer_type"),
               "hypothesis","crm_customer",_ref("customers",customer),
               customer.get("updated_at"),"internal_classification",
               subject_entity_id=customer_id),
        # A free-text profile/note is a research clue, NOT direct verified
        # buyer usage or a quote. Owner-attested CARD source is separate.
        _claim("company_profile",customer.get("profile_md"),"hypothesis",
               "crm_profile",_ref("customers",customer),
               customer.get("updated_at"),"profile",
               subject_entity_id=customer_id),
        _claim("owner_notes",customer.get("notes"),"hypothesis",
               "crm_note",_ref("customers",customer),
               customer.get("updated_at"),"owner_note",
               subject_entity_id=customer_id),
    ]
    # An importer's, outside Agent's or operator's research hypothesis is
    # not a first-hand buyer expression of interest. This distinction
    # matters even when the guess happens to name a real seller grade.
    for item in intake:
        ref=_ref("intake",item)
        source=str(item.get("source") or "crm_intake")
        evidence.append(_claim("imported_product_hypotheses",
            ", ".join(map(str,_array(item.get("products_json")))),
            "hypothesis",source,ref,item.get("created_at"),
            "external_unverified_suggestion",source_url=next(iter(
                _array(item.get("evidence_json"))),None)))
        evidence.append(_claim("imported_company_research",
            item.get("notes"),"hypothesis",source,ref,
            item.get("created_at"),"external_unverified_research",
            source_url=next(iter(_array(item.get("evidence_json"))),None)))
    for item in card:
        ref=_ref("card_application",item)
        confirmed=SOURCES.owner_attested_card(item,customer_id,owner_user_id)
        kind="buyer_interest" if confirmed else "hypothesis"
        level="owner_attested" if confirmed else "unconfirmed_card_note"
        evidence.extend((
            _claim("card_grade_interest",item.get("card_excerpt"),kind,
                   "owner_attested_card" if confirmed else "unverified_card",
                   ref,item.get("confirmed_at"),level,
                   subject_entity_id=customer_id if confirmed else None),
            _claim("card_separate_need",item.get("separate_need"),kind,
                   "owner_attested_card" if confirmed else "unverified_card",
                   ref,item.get("confirmed_at"),level,
                   subject_entity_id=customer_id if confirmed else None),
        ))
    # CRM's official crawler can confirm its own discovery of broad
    # company application keywords, not grade use. The captured excerpt
    # must be independently reviewable before classifying it buyer_fact.
    for item in official_jobs:
        try:
            payload=json.loads(item.get("result_json") or "{}")
        except (TypeError,ValueError):
            continue
        if not isinstance(payload,dict):continue
        for finding in (payload.get("official_findings") or [])[:8]:
            if not isinstance(finding,dict):continue
            site=str(finding.get("site") or "").strip().lower().removeprefix("www.")
            expected=str(customer.get("domain") or "").strip().lower().removeprefix("www.")
            if not SOURCES.official_site_bound(finding,expected):continue
            terms=finding.get("application_keywords") or []
            if isinstance(terms,list):
                evidence.append(_claim(
                    "official_research_broad_sector_terms",", ".join(
                        str(w) for w in terms[:12]),
                    "hypothesis","crm_official_crawler",
                    _ref("crm_intake_research_jobs",item),
                    item.get("updated_at"),"broad_category_only",
                    subject_entity_id=customer_id))
    verified_inbound=[]
    for item in inbound:
        trusted=SOURCES.verified_buyer_inbound(
            item,customer_id,contacts,customer.get("domain"))
        if trusted:verified_inbound.append(item)
        evidence.append(_claim(
            "verified_buyer_message" if trusted else "unverified_inbound_sender",
            item.get("body_text"),
            "buyer_fact" if trusted else "hypothesis",
            "matched_inbound_email" if trusted else "unverified_inbound_email",
            _ref("email_inbound",item),item.get("received_at_bj"),
            "matched_contact_or_domain" if trusted else "sender_unverified",
            subject_entity_id=customer_id if trusted else None,
            max_chars=None if trusted else 1100))
    for item in opps:
        evidence.append(_claim("internal_opportunity_need",item.get("demand_summary"),
            "hypothesis","crm_opportunity",_ref("opportunity",item),
            item.get("updated_at"),"internal_note",
            subject_entity_id=customer_id))
    for item in catalogue:
        evidence.append(_claim("seller_grade",item["code"],"supplier_capability",
             "current_sellable_catalogue","products:"+item["code"],"",
             "seller_master",subject_entity_id="LANJING"))
    # Product shortlists are suggestions only. Avoid inferring customer
    # purchase of a product from master catalogue or the unverified notes.
    candidates=[]
    try:
        import first_touch_catalog_supply_offers as SUGGEST
        available={x["code"]:x for x in catalogue}
        candidates=SUGGEST.provider_options(conn,customer_id,available,repository=repository)
    except Exception:
        if repository is not None:raise
    # Preserve tentative imported SKU ideas only as supplier OFFER OPTIONS,
    # with explicit low-confidence origin. An externally suggested grade is
    # never proof of a buyer order, demand or grade-specific technical fit.
    catalogue_by_code={str(x["code"]).upper():x for x in catalogue}
    grade_index=MASTER.catalogue_index(catalogue)
    seen={grade_index.get(str(x.get("code") or "").upper(),
                          str(x.get("code") or "").upper()) for x in candidates}
    if customer.get("source_primary")=="Prospect Discovery" and customer.get("source_ref"):
        import prospect_product_readiness_v3 as PRODUCT_V3
        prospect=one("SELECT * FROM prospect_candidates WHERE id=? AND crm_customer_id=?",(customer["source_ref"],customer_id))
        if prospect and PRODUCT_V3.host(customer.get("domain")) and PRODUCT_V3.host(customer.get("domain"))==PRODUCT_V3.host(prospect.get("domain") or prospect.get("website")):
            decision=PRODUCT_V3.offer_context(conn,prospect,repository=repository.score if repository else None,catalogue_repository=repository)
            for item in decision["official_grade_evidence"]:
                evidence.append(_claim("official_product_listing_not_purchase",item["product_code"],"buyer_fact","same_domain_original_page","prospect_evidence:"+str(item["evidence_id"]),verified="official_listing_only",subject_entity_id=customer_id,source_url=item["source_url"]))
            for item in [x for x in decision["ranking"] if x["score"]>0][:12]:
                code=grade_index.get(str(item["code"]).upper())
                if code not in catalogue_by_code or code in seen:continue
                candidates.append({"code":code,"public_grade":item["code"],"category":catalogue_by_code[code].get("category"),"basis":"official_application_or_listing_not_purchase","buyer_purchase_confirmed":False,"buyer_grade_usage_confirmed":False,"technical_fit_confirmed":False,"source":"prospect_same_domain_original_page","source_ref":"prospect_evidence:"+str(item["evidence_id"]),"matched_applications":[],"matched_business_types":[],"family":"unconfirmed_category"})
                seen.add(code)
    for intake_row in intake:
        for unverified in _array(intake_row.get("products_json"))[:20]:
            spoken=str(unverified or "").strip().upper().replace(" ","-")
            code=grade_index.get(spoken)
            if code in catalogue_by_code and code not in seen:
                candidates.append({
                    "code":code,"public_grade":spoken,
                    "category":catalogue_by_code[code].get("category"),
                    "basis":"external_intake_unverified_grade_hypothesis",
                    "buyer_purchase_confirmed":False,
                    "buyer_grade_usage_confirmed":False,
                    "technical_fit_confirmed":False,
                    "source":"external_unverified_intake",
                    "source_ref":_ref("intake",intake_row),
                    "matched_applications":[],"matched_business_types":[],
                    "family":"unconfirmed_category",
                })
                seen.add(code)
    # External JSON payloads do not contain smtp credentials; verified
    # recipient fields are separate from marketing/supplier evidence.
    rec={k:recipient.get(k) for k in
         ("id","name","role","role_class","email","email_type","whatsapp","wechat",
          "verify_result","verified_at","is_do_not_send")}
    from contact_identity_policy import recipient_context
    rec["identity_and_greeting"]=recipient_context(rec)
    rec["channel"]=channel
    correspondence={
        # A follow-up must see what was actually sent, not merely a subject.
        # Unsent drafts/queued Message-IDs never qualify as sales history.
        "sent_email":sent,
        "inbound_email":[{k:v for k,v in x.items() if k!="body_text"} for x in inbound],
        "quote_history":quotes,
        "opportunities":opps,
        "has_prior_sent_email":bool(sent),
        "has_matched_buyer_reply":bool(verified_inbound),
    }
    delivery={
        "customer_excluded":bool(customer.get("excluded")),
        "customer_exclusion_reason":customer.get("exclude_reason"),
        "customer_stop_reason":customer.get("stop_reason"),
        "recipient_do_not_send":bool(recipient.get("is_do_not_send")),
        "recipient_verified":bool(recipient.get("verified_at")),
        "sender_owner_id":owner_user_id,
        "existing_sent_message_ids":[x.get("smtp_message_id") for x in sent],
        "approval_required":True,
        "transport_authority":False,
    }
    return C.CommercialContextV1(
        customer_id=customer_id, contact_id=rec.get("id"),
        owner_user_id=owner_user_id,stage=_stage(stage),channel=channel,
        as_of=as_of,company={k:customer.get(k) for k in
            ("id","name","domain","country","customer_type","status","owner_user_id")},
        recipient=rec,evidence=_dedupe_evidence(evidence),
        seller_catalogue=catalogue,seller_offer_candidates=candidates,
        correspondence=correspondence,
        stage_requirements={"latest_opportunity":opps[0] if opps else None,
                            "latest_quote":quotes[0] if quotes else None,
                            "historical_sent_count":len(sent)},
        delivery_constraints=delivery,policy_version=policy_version,
    )
