"""Approval-only initial outreach after an explicit *human* category promotion.

This bridge never promotes a candidate, authorizes an email, or sends one.
It deliberately uses evidence-bounded copy rather than suggesting a particular
SKU purchase. A persisted human category approval is mandatory.
"""
from __future__ import annotations

import datetime as dt
import json
import re

import agent_work_service as AW
import approval_budget_service as BUDGET
import customer_lifecycle_service as LIFECYCLE
import prospect_category_promotion_service as CATEGORY
import luoke_business_context as BRAND
from db import get_conn

VERSION="category-approved-first-touch-v1"
MAX_PER_RUN=2
RETRY_COOLDOWN_HOURS=12
MAX_EMAIL_VERIFICATIONS_PER_ATTEMPT=3
BUSINESS_ROLE_ORDER={
    "procurement":0,"supply_chain":1,"rd":2,"technical":3,
    "product":4,"management":5,
}
ATTEMPTS_TABLE="""CREATE TABLE IF NOT EXISTS category_first_touch_attempts(
 candidate_id TEXT PRIMARY KEY,
 last_block TEXT,
 attempted_at TEXT NOT NULL,
 retry_after TEXT
)"""


def _source_category(notes):
    match=re.search(r"产品类别：([^；\n]{1,180})",str(notes or ""))
    if not match:return []
    allowed={
        "Antioxidant","UV Stabilization","UV Absorber",
        "Flame Retardant","Light Stabilization",
        "Masterbatch Production","Polymer Compounding",
        "Polymer Additives Distribution",
    }
    return [s.strip() for s in match.group(1).split(",") if s.strip() in allowed][:3]


def _contact_order(formal,source):
    """Prefer a proved business role over a general referral mailbox.

    Do not rank an email higher merely because it is marked as primary:
    procurement/supply-chain and technical contacts are stronger recipients
    for an additive sourcing enquiry. Every candidate still has to satisfy
    the same exact-first-party email and MX/send guards.
    """
    import lanjing_contact_priority as PURPOSE
    role_rank=PURPOSE.prospect_rank(source)[0]
    return (role_rank,-int(bool(formal.get("is_primary"))),
            -float(source.get("confidence") or 0),str(formal["id"]))


def _message(customer,categories):
    name=str(customer.get("name") or "your company").strip()
    # The category in the subject/body is the *customer's web-facing product
    # area*, not a claim they import/buy any particular item.
    label=(
        "UV/light stabilizer additives" if "UV Stabilization" in categories
        else "flame-retardant additives" if "Flame Retardant" in categories
        else "antioxidant additives" if "Antioxidant" in categories
        else "masterbatch production" if "Masterbatch Production" in categories
        else "polymer compounding" if "Polymer Compounding" in categories
        else "polymer additive distribution" if "Polymer Additives Distribution" in categories
        else "plastic additives"
    )
    import first_touch_subject_policy as SUBJECT
    source=[{"type":"human_approved_official_business_category",
             "categories":categories}]
    application=SUBJECT.verified_application_hint(source)
    subject=("Polymer additive supply for "+application if application
             else "Polymer additive supply | Qingdao Lanjing Chemical")
    text=(
        f"Dear {name} Team,\n\n"
        "I am Alex Li from Qingdao Lanjing Chemical Co., Ltd., "
        "a China-based supplier of polymer and rubber additives.\n\n"
        f"We came across your company's public information about {label}. "
        "We support international customers in sourcing polymer additives "
        "from China, including antioxidants and light stabilizers.\n\n"
        "May I ask whether your team evaluates or sources these types of additives? "
        "If another colleague handles purchasing or technical evaluation, "
        "I would appreciate being directed to the appropriate contact.\n\n"
        "If there is a potential fit, we would be glad to discuss the "
        "specifications and documents relevant to your requirements.\n\n"
        "Best regards,"
    )
    return subject,text


def _check(conn,cid):
    r=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not r:return {"blocked":"prospect_not_found"}
    candidate=dict(r)
    custid=candidate.get("crm_customer_id")
    if candidate.get("discovery_status")!="promoted_to_crm" or not custid:
        return {"blocked":"human_category_promotion_not_completed"}
    human=conn.execute(
        """SELECT 1 FROM change_log
           WHERE entity='prospect_candidates' AND entity_id=?
             AND field='discovery_status' AND new_value='promoted_to_crm'
             AND actor='human_category_review'
           LIMIT 1""",(cid,),
    ).fetchone()
    if not human:return {"blocked":"no_human_category_approval_audit"}
    customer=conn.execute("SELECT * FROM customers WHERE id=?",(custid,)).fetchone()
    if not customer:return {"blocked":"customer_missing"}
    customer=dict(customer)
    if customer.get("source_ref")!=cid or customer.get("source_primary")!="Prospect Discovery":
        return {"blocked":"customer_promotion_identity_mismatch"}
    if customer.get("owner")=="Iris Sun":
        return {"blocked":"other_customer_owner"}
    notes=str(customer.get("notes") or "")
    if "人工类别适配入库" not in notes or "具体 SKU 采购未证实" not in notes:
        return {"blocked":"category_human_review_provenance_missing"}
    categories=_source_category(notes)
    if not categories:return {"blocked":"no_audited_category"}
    if BRAND.PUBLIC_BRAND!="lanjing":
        return {"blocked":"lanjing_brand_required"}
    sendguard=LIFECYCLE.automatic_outreach_guard(conn,custid)
    if not sendguard["allowed"]:
        return {"blocked":"customer_lifecycle_blocked","reason":sendguard.get("blocked")}
    # A cancelled/failed/scheduled/sent message is still a previous contact
    # attempt. Never silently replace it with a different cold email.
    if conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? LIMIT 1",(custid,)).fetchone():
        return {"blocked":"already_has_email_outbox"}
    if conn.execute("SELECT 1 FROM whatsapp_outbox WHERE customer_id=? LIMIT 1",(custid,)).fetchone():
        return {"blocked":"already_has_whatsapp_outbox"}
    if conn.execute(
        """SELECT 1 FROM events WHERE customer_id=?
           AND direction IN ('out','outbound') AND channel IN ('email','whatsapp','linkedin','phone')
           AND COALESCE(event_type,'')<>'准备' LIMIT 1""",(custid,),
    ).fetchone():
        return {"blocked":"previous_outreach_event"}
    import prospect_inventory_v3 as INV
    if not INV.first_touch_clear(conn,custid):
        return {"blocked":"existing_communication_or_initial_work"}
    # Only promote the exact first-party accepted prospect contact, never
    # a new email inferred from a guessed address or web search snippet.
    options=[]
    for source in conn.execute(
        """SELECT * FROM prospect_contacts WHERE candidate_id=?
           AND verification_status='accepted' ORDER BY is_primary DESC,confidence DESC,id""",
        (cid,),
    ):
        x=dict(source)
        if not CATEGORY.eligible_contact(x,candidate.get("domain") or candidate.get("website")):
            continue
        for formal in conn.execute(
            """SELECT * FROM contacts WHERE customer_id=? AND LOWER(email)=LOWER(?)
               ORDER BY is_primary DESC,id""",(custid,x["email"]),
        ):
            f=dict(formal)
            import lanjing_contact_priority as PURPOSE
            if not PURPOSE.cold_referral_eligible(f):continue
            if f["is_do_not_send"] or f.get("email_status") in ("hard_bounce","invalid"):
                continue
            if f"Prospect {cid} / contact {x['id']}" not in str(f.get("notes") or ""):
                continue
            options.append((f,x))
    import prospect_post_promotion_v3 as POST
    if POST.blocks_business(conn,custid):
        return {"blocked":"business_evidence_review","provider_calls":0}
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled():
        stage=PROCUREMENT_STAGE.assessment(conn,custid)
        if stage["scoped"]:
            if not stage["ready"]:return {"blocked":"procurement_research_wait","procurement":stage,"provider_calls":0}
            selected=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                                   (stage["selected_contact_id"],custid)).fetchone()
            if not selected:return {"blocked":"procurement_contact_missing"}
            options=[(dict(selected),{})]
    if not options:return {"blocked":"no_linked_verified_official_email"}
    # Multiple accepted Prospect records can refer to the same formal CRM
    # mailbox; never spend several MX checks on a duplicated address.
    unique={}
    for formal,source in options:
        prior=unique.get(formal["id"])
        if prior is None or _contact_order(formal,source)<_contact_order(*prior):
            unique[formal["id"]]=(formal,source)
    options=sorted(unique.values(),key=lambda pair:_contact_order(*pair))
    timing=AW._safe_send_time(customer,"email")
    if not timing.get("send_at_beijing"):
        return {"blocked":"no_safe_recipient_timezone"}
    budget=BUDGET.check(conn,"email",customer_id=customer["id"])
    if not budget["allowed"]:
        return {"blocked":"pending_approval_capacity_full"}
    # A failed MX check on the first (often general) mailbox must not strand
    # a human-approved customer when another independently accepted and
    # linked official business mailbox is usable. Bound verification attempts.
    attempted=[]
    selected=None
    for formal,source in options[:MAX_EMAIL_VERIFICATIONS_PER_ATTEMPT]:
        verified=AW._verify_email(conn,formal)
        attempted.append(verified.get("result") or "undetermined")
        if verified.get("result")!="通过":
            continue
        fresh=conn.execute("SELECT * FROM contacts WHERE id=?",(formal["id"],)).fetchone()
        if not fresh or fresh["is_do_not_send"] or fresh["email_status"] in (
            "hard_bounce","invalid"
        ):
            continue
        selected=dict(fresh)
        break
    if not selected:
        return {"blocked":"contact_email_not_sendable",
                "verification":attempted[0] if attempted else "undetermined",
                "official_contact_candidates":len(options),
                "checked_contacts":len(attempted)}
    import lanjing_generic_recipient_review as GENERIC_PREFLIGHT
    gate=GENERIC_PREFLIGHT.before_new_cold_draft(
        conn,customer["id"],selected["email"])
    if not gate["allowed"]:
        return {"blocked":"recipient_prewrite_research",
                "recipient_review":gate,"provider_calls":0}
    return {"candidate_id":cid,"customer":customer,"contact":selected,
            "categories":categories,"timing":timing}


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("category_first_touch", none_failure="no_validated_copy")
def _ai_message(conn, customer, contact, categories):
    """Routed Provider drafts from audited human-category evidence only."""
    import email_ai_provider as AIP
    import lanjing_initial_outreach_service as FIRST
    import email_generation_preflight as PRE
    if not PRE.new_first_touch(conn,customer,contact)["allowed"]:return None
    state=AIP.provider_status()
    if not state.get("callable") or state.get("mode")=="fake":
        return None
    import multi_sales_email_policy as SENDER
    try:employee=SENDER.ai_sender_context(conn,customer["id"])
    except Exception:return None
    identity=dict(BRAND.COMPANY)
    if employee:identity.update(sender_name=employee["sender_display_name"],sender_email=employee["sender_email"],sender_tel="",sender_whatsapp="")
    business=BRAND.provider_context(conn,technical=False)
    business={**business,"company":identity}
    import first_touch_catalog_supply_offers as OFFERS
    import ai_product_master_service as MASTER
    from contact_identity_policy import load_customer_contacts, recipient_context
    catalogue=MASTER.load(conn)
    candidates=[]
    try:
        candidates=OFFERS.provider_options(conn,customer["id"],{p["code"]:p for p in catalogue})
    except Exception:
        pass  # Optional ranking must not restrict the genuine seller catalogue.
    customer_contacts=load_customer_contacts(conn,customer.get("id"))
    identity_ctx=recipient_context(
        contact,customer_contacts=customer_contacts,company_name=customer.get("name"))
    direct_person=bool(identity_ctx.get("direct_to_person"))
    target_name=str(identity_ctx.get("target_person_name") or "").strip()
    context={
        "company_id":"LANJING",
        "company_identity":identity,
        "luoke_business_context":business,
        "business_relation_state":"not_contacted",
        "prospect":{"company_name":customer["name"],
                    "country":customer.get("country"),
                    "domain":customer.get("domain"),
                    "company_type":customer.get("customer_type")},
        "contact":{"name":contact.get("name"),"role":contact.get("role"),
                   "role_class":contact.get("role_class"),"email":contact.get("email"),
                   "identity_and_greeting":identity_ctx},
        "strategy":{"channel":"email","gateway_mode":not direct_person,
                    "objective":(
                        f"Address {target_name} directly by name to make a relevant "
                        "supplier introduction (do not use '<Company> Team' or generic "
                        "forwarding-request wording); choose an easy next step."
                        if direct_person else
                        "Make a relevant supplier introduction worth forwarding to purchasing; choose an easy next step.")},
        "seller_catalogue":catalogue,"allowed_products":catalogue,
        "seller_offer_candidates":candidates,"product_matches":[],
        "evidence":[{"type":"human_approved_official_business_category",
                     "categories":categories}],
        "constraints":[
            "Use independently human-reviewed public categories as buyer evidence; select relevant genuine seller products autonomously.",
            "Do not imply this customer buys, uses, or needs an additive.",
            "No invented seller SKU or buyer SKU purchase claim, unverified stock, pricing, technical claims, offer promises or factory ownership.",
            "Lanjing is independent of Luoke and sources/supplies polymer additives from China; do not claim factory ownership or advertise a trading-company label.",
            "Do not include signature; the CRM appends its own.",
            "This is only an editable draft; human approval is mandatory.",
        ],
    }
    try:
        proposed=AIP.generate_initial_outreach(context)
        subject=str(proposed.get("suggested_subject") or "").strip()
        import first_touch_subject_policy as SUBJECT
        subject,_=SUBJECT.supplier_subject(
            subject,evidence=[{"type":"human_approved_official_business_category",
                               "categories":categories}])
        body=str(proposed.get("suggested_body") or "").strip()
        confidence=float(proposed.get("confidence") or 0)
        # Source-approved categories, real sender and human review own the
        # safety decision; risk labels/length/confidence are only advice.
        errors=FIRST.copy_errors(subject,body)
        errors.extend(BRAND.validate_customer_facing_text(
            subject+"\n"+body,task_allowed_products=catalogue,
            sellable_products=catalogue))
        if not subject or not body:errors.append("missing_subject_or_body")
        if len(subject)>998 or len(body)>20000:errors.append("copy_size_limit")
        if errors:
            import ai_mail_validation_log as LOG
            LOG.record(conn,lane="category_first_touch",stage="post_provider",reasons=errors,
                       customer_id=customer["id"],contact_id=contact["id"],calls=LOG.CALLS.get())
            return None
        return {"subject":subject,"body":body,
                "sender_binding":({k:employee[k] for k in ("user_id","mailbox_account_id","signature_hash")} if employee else None),
                "recipient_binding":{"customer_id":customer["id"],"contact_id":contact["id"],"email":contact["email"],"owner_user_id":customer.get("owner_user_id")},
                "provider":{"mode":state["mode"],"model":state["effective_model"]},
                "prompt_version":AIP.INITIAL_OUTREACH_PROMPT_VERSION,
                "provider_calls":int((proposed.get("_provider_audit") or {}).get("result_delivery_source") in ("new_codex_execution","cli_output_recovered","new_http_execution","new_antigravity_execution")) if (proposed.get("_provider_audit") or {}).get("result_delivery_source") else None,
                "metadata":{"source_category_evidence":categories,
                            "human_category_review":True,
                            "copy_origin":"ai_provider",
                            "ai_provider_required":True}}
    except AIP.ProviderQuotaError:
        raise
    except Exception:
        return None


def prepare(conn,cid,*,ai_draft=None):
    """One transaction around dedup + draft insert; on failure leaves no draft."""
    if not conn.in_transaction:conn.execute("BEGIN IMMEDIATE")
    data=_check(conn,cid)
    if data.get("blocked"):return {"ok":False,"candidate_id":cid,**data}
    customer,contact=data["customer"],data["contact"]
    # A closed/open task with this marker must not lead to duplicate first
    # touches; the existing task and its outbox history remain authoritative.
    marker=f"agent_source=prospect:{cid}:initial"
    existing=conn.execute(
        "SELECT 1 FROM tasks WHERE customer_id=? AND note LIKE ? LIMIT 1",
        (customer["id"],marker+"\n%"),
    ).fetchone()
    if existing:return {"ok":False,"blocked":"existing_first_touch_task"}
    # No customer-facing copy without a complete Provider result.
    if not ai_draft or (ai_draft.get("provider") or {}).get("mode") not in (
            "codex","http","antigravity"):
        return {"ok":False,"candidate_id":cid,"blocked":"ai_provider_required"}
    binding=ai_draft.get("recipient_binding")
    if binding and binding!={"customer_id":customer["id"],"contact_id":contact["id"],"email":contact["email"],"owner_user_id":customer.get("owner_user_id")}:
        return {"ok":False,"blocked":"recipient_changed_during_provider"}
    task_id,created_task=AW._ensure_task(
        conn,customer["id"],cid,"gateway",data["timing"]["send_at_beijing"],"email",
    )
    if not created_task:return {"ok":False,"blocked":"existing_first_touch_task"}
    ai_draft=dict(ai_draft)
    ai_draft["metadata"]={**(ai_draft.get("metadata") or {}),
        "source_candidate_id":cid,"human_category_review":True,
        "categories":data["categories"],"approval_required":True,
        "sku_purchase_claim":False}
    ai_draft["audit_reason"]=(
        f"已人工审核类别的潜客 {cid}；由真实AI Provider依据类别证据形成待审核"
        "首封，未经人工批准不得发送")
    draft=AW._create_email_draft(
        conn,customer,contact,task_id,cid,"gateway",ai_draft,
        actor="human_category_post_promotion",
    )
    if not draft.get("created"):
        # Caller rolls back the task in the same transaction.
        return {"ok":False,"candidate_id":cid,
                "blocked":draft.get("blocked") or "outbox_not_created",
                "task_id":task_id}
    return {"ok":True,"candidate_id":cid,"customer_id":customer["id"],
            "task_id":task_id,"outbox_id":draft["outbox_id"],
            "status":"awaiting_approval","send_at_beijing":data["timing"]["send_at_beijing"],
            "no_send":True,"provider_calls":ai_draft.get("provider_calls")}


def prepare_once(candidate_id):
    import email_ai_provider as AIP
    if AIP.quota_wait_state("generate_initial_outreach_v1"):
        return {"ok":False,"candidate_id":candidate_id,"blocked":"provider_quota_wait","provider_calls":0}
    conn=get_conn()
    try:
        # Preflight, release all SQL locks, then call routed Codex.
        initial=_check(conn,candidate_id)
        if initial.get("blocked"):
            # The pre-AI review is a durable, bounded investigation ticket,
            # not a drafted email. Keep the ledger; discard other failed
            # checks as before.
            if initial["blocked"]=="recipient_prewrite_research":
                conn.commit()
            else:
                conn.rollback()
            return {"ok":False,"candidate_id":candidate_id,**initial}
        conn.commit()
        ai_draft=_ai_message(conn,initial["customer"],initial["contact"],
                             initial["categories"])
        if not ai_draft:
            conn.rollback()
            if AIP.quota_wait_state("generate_initial_outreach_v1"):
                return {"ok":False,"candidate_id":candidate_id,"blocked":"provider_quota_wait","provider_calls":0}
            return {"ok":False,"candidate_id":candidate_id,
                    "blocked":"ai_provider_unavailable_or_copy_rejected",
                    "provider_calls":None,"provider_call_count_unknown":True}
        conn.commit()
        out=prepare(conn,candidate_id,ai_draft=ai_draft)
        if out.get("ok"):conn.commit()
        else:conn.rollback()
        return out
    except AIP.ProviderQuotaError:
        conn.rollback()
        return {'ok':False,'candidate_id':candidate_id,'blocked':'provider_quota_wait','provider_calls':0}
    except Exception:
        conn.rollback();raise
    finally:conn.close()


def pending(conn):
    """Unsent human category promotions without a prior outreach attempt."""
    import database_access as DB_ACCESS
    has_table=DB_ACCESS.table_exists(conn,"category_first_touch_attempts")
    rows=[dict(r) for r in conn.execute(
        """SELECT p.id,p.company_name,p.crm_customer_id
           FROM prospect_candidates p
           JOIN customers c ON c.id=p.crm_customer_id
           WHERE p.discovery_status='promoted_to_crm'
             AND c.source_primary='Prospect Discovery'
             AND c.notes LIKE '%人工类别适配入库%'
             AND EXISTS(SELECT 1 FROM change_log l WHERE l.entity='prospect_candidates'
                 AND l.entity_id=p.id AND l.field='discovery_status'
                 AND l.new_value='promoted_to_crm' AND l.actor='human_category_review')
             AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.customer_id=c.id)
             AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w WHERE w.customer_id=c.id)
           ORDER BY p.updated_at DESC,p.id DESC""",
    )]
    if has_table:
        now=AW.now_str()
        recent=(dt.datetime.fromisoformat(now[:19])-dt.timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        cooldown={r["candidate_id"] for r in conn.execute(
            """SELECT candidate_id FROM category_first_touch_attempts WHERE retry_after>?
               AND (COALESCE(last_block,'') NOT IN ('pending_approval_capacity_full','personal_ai_sender_snapshot_stale')
                    OR attempted_at>?)""",(now,recent),
        )}
        rows=[r for r in rows if r["id"] not in cooldown]
    import prospect_inventory_v3 as INV
    _,duplicates=INV.canonical(conn)
    eligible=[r for r in rows if r["id"] not in duplicates and INV.first_touch_clear(conn,r["crm_customer_id"])]
    import daily_outreach_planner as PLANNER
    return PLANNER.reorder_with_country_cap(conn, eligible, customer_key="crm_customer_id", due_key=None)


def run_once(*,limit=MAX_PER_RUN):
    import email_ai_provider as AIP
    if AIP.quota_wait_state("generate_initial_outreach_v1"):
        return {"ok":True,"processed":0,"created_drafts":0,"waiting":"provider_quota_wait","provider_calls":0,"no_send":True}
    c=get_conn()
    try:
        c.execute(ATTEMPTS_TABLE)
        c.commit()
        if not BUDGET.check(c,"email")["allowed"]:
            return {"ok":True,"processed":0,"created_drafts":0,"waiting":"pending_approval_capacity_full","no_send":True}
        ids=[r["id"] for r in pending(c) if BUDGET.check(c,"email",customer_id=r["crm_customer_id"])["allowed"]][:max(0,min(int(limit),MAX_PER_RUN))]
    finally:c.close()
    import release_drain as DRAIN
    results=[]
    for cid in ids:
        if DRAIN.holding("crm"):break
        try:results.append(prepare_once(cid))
        except Exception as ex:
            results.append({"ok":False,"candidate_id":cid,
                            "blocked":"draft_preparation_error","error":str(ex)[:180]})
        item=results[-1]
        if item.get("blocked")=="provider_quota_wait":break
        c=get_conn()
        try:
            now=AW.now_str()
            retry=(dt.datetime.fromisoformat(now[:19])+
                   dt.timedelta(hours=RETRY_COOLDOWN_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                """INSERT INTO category_first_touch_attempts(
                   candidate_id,last_block,attempted_at,retry_after)
                   VALUES(?,?,?,?)
                   ON CONFLICT(candidate_id) DO UPDATE SET
                   last_block=excluded.last_block,
                   attempted_at=excluded.attempted_at,
                   retry_after=excluded.retry_after""",
                (cid,None if item.get("ok") else str(item.get("blocked") or "error"),now,
                 None if item.get("ok") else retry),
            )
            c.commit()
        finally:c.close()
    return {"ok":True,"processed":sum(x.get("blocked")!="provider_quota_wait" for x in results),
            "waiting": "provider_quota_wait" if any(x.get("blocked")=="provider_quota_wait" for x in results) else None,
            "created_drafts":sum(bool(x.get("ok")) for x in results),
            "results":results,"no_send":True}
