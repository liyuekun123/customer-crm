"""AQ-04C three-company *human-review* first-touch pilot.

Separate CRM approval proposals; never fabricate purchase, make a CRM customer,
enqueue/approve/disptach email, or create tasks on initialization.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
import sqlite3

import company_runtime_scope as CRS
import aq04_buyer_product_strategy as ICP
import aq04b_feedback_calibration as FB
import prospect_category_promotion_service as CPS
from db import now_str

VERSION="aq04c-first-touch-pilot-v1"
PILOT=("PRO-0008","PRO-0020","PRO-0026")
SOURCE={
"PRO-0008":("https://thmasterplast.com/product/",
            "THMP-AOX antioxidant processing, THMP-UV stabilization and THMP-FR masterbatches"),
"PRO-0020":("https://polymerasia.com/our-products/",
            "Antioxidant and UV functional masterbatch; LSZH cable compound is ATH/MDH based"),
"PRO-0026":("https://monchy.com/products/app-flame-retardants/",
            "Current flame retardant portfolio; Presafer and Gabriel-Chemie incumbent partners"),
}
TEMPLATES={
"PRO-0008":{
"subject":"Antioxidant and UV-stabilizer ingredients for masterbatch formulations",
"body":"""Hello TH MasterPlast team,

I am Alex Li from Qingdao Lanjing Chemical Co., Ltd., China.

I came across your THMP-AOX antioxidant and THMP-UV stabilizer masterbatch ranges. We supply polymer antioxidant and stabilizer ingredients, with technical data and samples available for formulation evaluation.

May I ask whether your team evaluates individual additive raw materials for its masterbatch formulations, or mainly sources ready-made additive packages? If relevant, could you direct me to your formulation or raw-material sourcing colleague?

I would be pleased to share a short list of suitable options once I understand the polymer system and performance requirements.

Thank you for your time.""",
"technical_questions":["Is antioxidant/UV masterbatch formulation done in-house?","Does the team buy individual stabilizer ingredients?","Who qualifies new raw materials?"],
"warnings":["THMP-AOX/UV/FR are company masterbatch grades, not evidence of raw material purchase.","Never quote AO/HALS/UV/FR SKU or a volume without requested specification."],
},
"PRO-0020":{
"subject":"Raw material screening for antioxidant and UV masterbatches",
"body":"""Hello Polymer Asia team,

I am Alex Li from Qingdao Lanjing Chemical Co., Ltd., China.

I saw that Polymer Asia produces functional additive masterbatches, including antioxidant and UV masterbatches, alongside polymer compounds. We supply polymer stabilizer ingredients and can provide TDS, COA and small samples for technical qualification.

Does your technical or purchasing team evaluate individual antioxidant or light-stabilizer ingredients for its in-house formulations? If so, I would welcome the opportunity to understand your resin systems and performance targets before suggesting any grades.

Could you kindly forward my message to the person handling additive raw material qualification?

Thank you for your time.""",
"technical_questions":["Are antioxidants and UV ingredients bought separately or as blends?","What polymer resin and weathering target matter?","Who handles raw material qualification?"],
"warnings":["UV Masterbatch does not prove HALS or UV absorber chemistry.","The LSZH offering mentions ATH/MDH; do not suggest BDP/DBDPE as existing or automatically suitable."],
},
"PRO-0026":{
"subject":"Complementary polymer additive sourcing opportunities",
"body":"""Hello De Monchy team,

I am Alex Li from Qingdao Lanjing Chemical Co., Ltd., China.

I have been reviewing De Monchy’s polymer additive and flame-retardant portfolio. I understand that you already work with established manufacturing partners, so I am not approaching you with a generic replacement offer.

We supply selected antioxidants, light stabilizers and flame retardants for polymer applications. I would like to explore whether there are any complementary product specifications, application niches or sourcing gaps where an additional supplier could be useful.

Could you please point me toward the colleague responsible for evaluating new polymer additive suppliers? I can share relevant technical documentation and samples for any area you identify.

Thank you for your time.""",
"technical_questions":["Is there an uncovered technical specification or territory?","Are additional manufacturers permitted in existing portfolio categories?","Who approves new suppliers or new product categories?"],
"warnings":["Presafer and Gabriel-Chemie partnerships are independently known.","No direct replacement promise and no claim that De Monchy needs APP/MPP/BDP or any SKU."],
},
}
DDL="""CREATE TABLE IF NOT EXISTS aq04c_review_proposals(
 candidate_id TEXT PRIMARY KEY,
 prospect_contact_id TEXT NOT NULL,
 recipient_email TEXT NOT NULL,
 subject TEXT NOT NULL,
 body_text TEXT NOT NULL,
 evidence_url TEXT NOT NULL,
 review_hash TEXT NOT NULL,
 policy_hash TEXT NOT NULL,
 stage TEXT NOT NULL CHECK(stage IN ('needs_human_promotion','needs_contact_verification','ready_for_explicit_outbox_handoff','review_requires_refresh','already_in_outbox')),
 revision INTEGER NOT NULL CHECK(revision>0),
 edited_by TEXT NOT NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)"""
INDEX="CREATE INDEX IF NOT EXISTS aq04c_proposals_updated ON aq04c_review_proposals(updated_at)"


def scope():
    if CRS.active_company() != "LANJING":
        raise ValueError("AQ04C proposals belong only to the active Lanjing workspace")


def ensure_schema(conn):
    conn.execute(DDL)
    conn.execute(INDEX)


def _selected_contact(conn,cid):
    p=dict(conn.execute("SELECT id,domain,website FROM prospect_candidates WHERE id=?",(cid,)).fetchone())
    rows=[dict(r) for r in conn.execute(
        "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted' ORDER BY is_gateway DESC, confidence DESC,id",
        (cid,))]
    good=[r for r in rows if CPS.eligible_contact(r,p.get("domain") or p.get("website"))]
    if len(good)!=1:
        raise ValueError("AQ04C requires exactly one independently accepted company-domain gateway")
    return good[0]


def _validated(conn,cid):
    scope()
    if cid not in PILOT:raise ValueError("not in the three-company pilot")
    fit=ICP.evaluate(conn,cid)
    if not fit["ready_for_human_development_preparation"]:
        # AQ04A marks an already-promoted buyer as not a NEW candidate. That is
        # expected after explicit AQ02C human promotion, not a new restriction.
        candidate=dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone())
        linked=FB.FUNNEL._eligible_customer(conn,candidate)
        if not (
            linked and candidate["discovery_status"]=="promoted_to_crm"
            and fit["source_verdict"]=="can_develop"
            and fit["identity_verified"]
            and fit["official_contact_summary"]["source_verified"]
            and fit["buyer_fit_recorded"] in {"target_buyer","distributor_buyer"}
            and fit["business_role"] in {"masterbatch_producer","compounder","additive_distributor","film_processor"}
            and fit["category_topics"]
        ):
            raise ValueError("buyer identity/category preflight not ready")
    if fit["exact_sku_purchase_proven"] or fit["outbound_authorized"]:
        raise ValueError("unexpected AI recommendation boundary")
    contact=_selected_contact(conn,cid)
    if not fit.get("review_hash") or not fit.get("policy_hash"):
        raise ValueError("independent official-review hash missing")
    return fit,contact


def preview_body(conn,body):
    row=conn.execute(
        "SELECT signature_text FROM email_signature_settings WHERE company_id='LANJING'"
    ).fetchone()
    if not row or not str(row[0] or "").strip() or "Qingdao Lanjing Chemical" not in row[0]:
        raise ValueError("Lanjing signature not configured")
    if re.search(r"(?i)\bbest regards\b",body) or "luoke" in body.lower():
        raise ValueError("Body must contain no additional closing or legacy Luoke identity")
    return body.rstrip()+"\n\nBest regards,\n"+str(row[0]).strip()


def _schema_present(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='aq04c_review_proposals' AND type='table'").fetchone())


def _stage(conn,cid,fit):
    row=conn.execute("SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not row or not row["crm_customer_id"]:
        return "needs_human_promotion"
    if row["discovery_status"] != "promoted_to_crm":
        return "review_requires_refresh"
    customer=FB.FUNNEL._eligible_customer(conn,dict(conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()))
    if not customer:
        return "review_requires_refresh"
    contact=conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
        (customer,_selected_contact(conn,cid)["email"].lower()),
    ).fetchone()
    if not contact or not contact["verified_at"] or contact["email_mx"]!=1 or contact["verify_result"]!="通过":
        return "needs_contact_verification"
    if conn.execute("SELECT id FROM email_outbox WHERE customer_id=? LIMIT 1",(customer,)).fetchone():
        return "already_in_outbox"
    return "ready_for_explicit_outbox_handoff"


def _prepared(conn,cid):
    fit,contact=_validated(conn,cid)
    row=conn.execute("SELECT * FROM aq04c_review_proposals WHERE candidate_id=?",(cid,)).fetchone() if _schema_present(conn) else None
    if row:
        row=dict(row)
        if row["review_hash"] != fit["review_hash"] or row["policy_hash"] != fit["policy_hash"] or row["prospect_contact_id"] != contact["id"]:
            stage="review_requires_refresh"
        else:stage=_stage(conn,cid,fit)
        base=row
    else:
        model=TEMPLATES[cid]
        base={"candidate_id":cid,"prospect_contact_id":contact["id"],
              "recipient_email":contact["email"],"subject":model["subject"],"body_text":model["body"],
              "evidence_url":SOURCE[cid][0],"revision":0,
              "review_hash":fit["review_hash"],"policy_hash":fit["policy_hash"],
              "edited_by":"seed","created_at":None,"updated_at":None}
        stage=_stage(conn,cid,fit)
    metrics=FB.read_one(conn,cid)["metrics"]
    return {
        **base,"company":fit["company"],"role":fit["business_role"],"stage":stage,
        "evidence_summary":SOURCE[cid][1],"technical_questions":TEMPLATES[cid]["technical_questions"],
        "warnings":TEMPLATES[cid]["warnings"],"full_body_preview":preview_body(conn,base["body_text"]),
        "commercial_actuals":metrics,
        "requires_explicit_promotion":stage=="needs_human_promotion",
        "outbound_authorized":False,"email_outbox_created":False,
        "sku_purchase_claimed":False,"approval_workflow":"AQ-02C human promotion -> CRM email verification -> explicit approval-queue handoff -> normal human approve/send",
        "immutable_scope":PILOT,"policy_version":VERSION,
    }


def get_one(conn,cid):
    scope()
    if cid not in PILOT:raise ValueError("not in AQ-04C pilot")
    return _prepared(conn,cid)


def get_all(conn):
    scope()
    # Historical read compatibility only: an ordinary failed preflight is
    # a blocked record, not a server failure. Never bypass _validated or
    # make a blocked proposal eligible for revision/handoff.
    items=[]
    blocked=[]
    for cid in PILOT:
        try:
            items.append(_prepared(conn,cid))
        except ValueError as exc:
            blocked.append({"candidate_id":cid,"stage":"review_requires_refresh",
                            "reason":str(exc),"outbound_authorized":False})
    return {"version":VERSION,"items":items,"cohort_size":len(PILOT),
            "available_count":len(items),"blocked_count":len(blocked),
            "blocked_items":blocked,
            "drafts_persisted":sum(x["revision"]>0 for x in items),
            "ready_for_handoff":sum(x["stage"]=="ready_for_explicit_outbox_handoff" for x in items),
            "real_replies":sum(x["commercial_actuals"]["verified_replies"] for x in items),
            "outbound_authorized":False,"automatic_send":False}


def seed(conn):
    scope()
    ensure_schema(conn)
    inserted=[]
    for cid in PILOT:
        fit,contact=_validated(conn,cid)
        existing=conn.execute("SELECT candidate_id FROM aq04c_review_proposals WHERE candidate_id=?",(cid,)).fetchone()
        if existing:continue
        model=TEMPLATES[cid]
        preview_body(conn,model["body"])
        stage=_stage(conn,cid,fit)
        now=now_str()
        conn.execute(
            """INSERT INTO aq04c_review_proposals
               (candidate_id,prospect_contact_id,recipient_email,subject,body_text,
                evidence_url,review_hash,policy_hash,stage,revision,edited_by,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,1,'template_seed',?,?)""",
            (cid,contact["id"],contact["email"],model["subject"],model["body"],
             SOURCE[cid][0],fit["review_hash"],fit["policy_hash"],stage,now,now),
        )
        inserted.append(cid)
    return {"inserted":inserted,"idempotent":not bool(inserted),
            "outbox_created":False,"promotions":0}


def revise(conn,cid,*,subject,body,revision,review_hash,policy_hash):
    scope()
    fit,contact=_validated(conn,cid)
    if not _schema_present(conn):raise ValueError("AQ04C proposals not installed")
    old=conn.execute("SELECT * FROM aq04c_review_proposals WHERE candidate_id=?",(cid,)).fetchone()
    if not old:raise ValueError("proposal not initialized")
    if old["review_hash"]!=review_hash or fit["review_hash"]!=review_hash or old["policy_hash"]!=policy_hash or fit["policy_hash"]!=policy_hash:
        raise ValueError("source review/policy hash changed, refresh before editing")
    subject=str(subject or "").strip()
    body=str(body or "").strip()
    if not 10<=len(subject)<=150 or not 120<=len(body)<=3200:
        raise ValueError("subject/body length out of expected human review range")
    if any(x in (subject+"\n"+body).lower() for x in ("luokechem.com","qingdao luoke","free of charge guaranteed")):
        raise ValueError("unverified legacy identity or guarantee in email")
    preview_body(conn,body)
    if old["prospect_contact_id"]!=contact["id"]:raise ValueError("gateway contact changed")
    next_revision=int(revision)+1
    changed=conn.execute(
        """UPDATE aq04c_review_proposals SET subject=?,body_text=?,edited_by='human_review',
           revision=?,updated_at=? WHERE candidate_id=? AND revision=?""",
        (subject,body,next_revision,now_str(),cid,int(revision)),
    ).rowcount
    if changed!=1:raise ValueError("proposal changed; reload before saving")
    return {"saved":True,"revision":next_revision,"outbox_created":False,"outbound_authorized":False}
