"""AQ-04B: auditable three-buyer feedback ledger and *non-automatic* calibration.

Public-product offerings and manual preparation notes cannot prove interest, exact
SKU purchase, or customer reply. Customer response annotations require a verified,
CRM-linked applied inbound reply. Business activity uses only linked CRM records.
No mail/WhatsApp enqueue, no promotion, no V2/V3/SKU model mutations.
"""
from __future__ import annotations
import json
import sqlite3
import uuid

import company_runtime_scope as CRS
import aq03_conversion_funnel as FUNNEL
import aq04_buyer_product_strategy as STRATEGY
from db import now_str

VERSION="aq04b-feedback-v1"
PILOT=("PRO-0008","PRO-0020","PRO-0026")
MANUAL_SIGNALS={
    "fit_reviewed","role_unverified","raw_material_sourcing_unknown",
    "incumbent_supplier","not_fit","application_needs_validation"
}
REPLY_SIGNALS={
    "interested","not_interested","quote_requested",
    "sample_requested","technical_question","wrong_contact"
}
CATEGORY_NONE="none"
DDL="""CREATE TABLE IF NOT EXISTS aq04b_feedback_reviews(
 id TEXT PRIMARY KEY,
 candidate_id TEXT NOT NULL,
 customer_id TEXT,
 review_hash TEXT NOT NULL,
 policy_hash TEXT NOT NULL,
 category TEXT NOT NULL,
 signal TEXT NOT NULL,
 source_kind TEXT NOT NULL CHECK(source_kind IN ('manual_review','crm_inbound_reply')),
 source_ref TEXT,
 note TEXT NOT NULL,
 actor TEXT NOT NULL CHECK(actor='human_review'),
 created_at TEXT NOT NULL,
 CHECK(length(trim(note)) BETWEEN 12 AND 800),
 CHECK((source_kind='manual_review' AND source_ref IS NULL AND customer_id IS NULL)
 OR (source_kind='crm_inbound_reply' AND source_ref IS NOT NULL AND customer_id IS NOT NULL))
)"""
TRIGGER_UPDATE="""CREATE TRIGGER IF NOT EXISTS aq04b_feedback_no_update
 BEFORE UPDATE ON aq04b_feedback_reviews
 BEGIN SELECT RAISE(ABORT,'AQ-04B feedback is append-only'); END"""
TRIGGER_DELETE="""CREATE TRIGGER IF NOT EXISTS aq04b_feedback_no_delete
 BEFORE DELETE ON aq04b_feedback_reviews
 BEGIN SELECT RAISE(ABORT,'AQ-04B feedback is append-only'); END"""


def ensure_schema(conn):
    conn.execute(DDL)
    conn.execute(TRIGGER_UPDATE)
    conn.execute(TRIGGER_DELETE)
    conn.execute("CREATE INDEX IF NOT EXISTS aq04b_feedback_by_candidate ON aq04b_feedback_reviews(candidate_id,created_at,id)")


def _table_ready(conn):
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aq04b_feedback_reviews'"
    ).fetchone())


def _replies(conn, customer_id):
    if not customer_id: return []
    return [dict(x) for x in conn.execute(
        """SELECT id,received_at_bj,kind,match_status,from_addr
           FROM email_inbound
           WHERE customer_id=? AND kind='reply' AND match_status='applied'
           ORDER BY received_at_bj DESC,id DESC""",(customer_id,))]


def _metrics(conn, cid):
    row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not row:return None
    customer_id=FUNNEL._eligible_customer(conn,dict(row))
    empty={"sent":0,"replied":0,"quoted":0,"sampled":0}
    counts=FUNNEL._commercial_events(conn,customer_id) if customer_id else empty
    # 'quoted' is a recorded quote, not proof the quote was delivered.
    sent=int(counts["sent"])
    replies=int(counts["replied"])
    return {
        "customer_id":customer_id,
        "crm_promoted":bool(customer_id),
        "sent_emails":sent,
        "verified_replies":replies,
        "quotes_recorded":int(counts["quoted"]),
        "samples_recorded":int(counts["sampled"]),
        "stage":("reply_received" if replies else
                 "email_sent_without_reply" if sent else
                 "crm_promoted_no_outreach" if customer_id else "candidate_only"),
        "quotes_are_not_proof_of_delivery":True,
        "no_verified_reply_does_not_mean_rejection":True,
    }


def read_one(conn,cid):
    if cid not in PILOT:
        raise ValueError("AQ-04B limited to three explicitly reviewed pilot prospects")
    fit=STRATEGY.evaluate(conn,cid)
    records=[]
    if _table_ready(conn):
        records=[dict(x) for x in conn.execute(
            """SELECT id,candidate_id,customer_id,review_hash,policy_hash,category,
                      signal,source_kind,source_ref,note,actor,created_at
               FROM aq04b_feedback_reviews WHERE candidate_id=?
               ORDER BY created_at DESC,id DESC""",(cid,))]
    metrics=_metrics(conn,cid)
    return {
        "version":VERSION,
        "candidate_id":cid,
        "company":fit["company"],
        "buyer_role":fit["business_role"],
        "category_options":[x["application"] for x in fit["category_topics"]],
        "human_preparation_ready":fit["ready_for_human_development_preparation"],
        "aq04_review_hash":fit["review_hash"],
        "policy_hash":fit["policy_hash"],
        "metrics":metrics,
        "verified_reply_refs":[{"id":r["id"],"received_at_bj":r["received_at_bj"]}
                               for r in _replies(conn,metrics["customer_id"])],
        "manual_signals":sorted(MANUAL_SIGNALS),
        "reply_signals":sorted(REPLY_SIGNALS),
        "reviews":records,
        "calibration":{"eligible":False,"decision":"insufficient_real_buyer_feedback",
                       "automatic_weight_change":False,
                       "reason":"Only after independent real customer replies and downstream commercial outcomes, reviewed by a human.",
                       "does_not_count_manual_notes_as_customer_replies":True},
        "permissions":{"human_review_only":True,"outbound_authorized":False,
                       "auto_promote":False,"changes_product_matching":False,
                       "append_only":True},
    }


def read_cohort(conn):
    items=[read_one(conn,cid) for cid in PILOT]
    replied=sum(x["metrics"]["verified_replies"]>0 for x in items)
    downstream=sum(x["metrics"]["quotes_recorded"]>0 or x["metrics"]["samples_recorded"]>0 for x in items)
    # Need genuinely independent customer conversations; pilot remains manual even then.
    sample_ready=(replied>=3 and downstream>=2)
    return {
        "version":VERSION,"cohort_size":len(items),"items":items,
        "actual":{"promoted":sum(x["metrics"]["crm_promoted"] for x in items),
                  "sent":sum(x["metrics"]["sent_emails"] for x in items),
                  "replies":sum(x["metrics"]["verified_replies"] for x in items),
                  "quotes_recorded":sum(x["metrics"]["quotes_recorded"] for x in items),
                  "samples_recorded":sum(x["metrics"]["samples_recorded"] for x in items),
                  "human_review_notes":sum(len(x["reviews"]) for x in items)},
        "calibration":{"data_sufficient_for_human_review":sample_ready,
                       "ready_for_automatic_weight_change":False,
                       "threshold":"At least 3 distinct pilot buyers with verified replies and 2 distinct with linked quotes or samples",
                       "state":"needs_human_calibration_review" if sample_ready else "waiting_for_real_customer_feedback"},
        "safety":{"no_automatic_promotion":True,"outbound_authorized":False,
                  "no_weight_write":True,"do_not_infer_purchase_from_official_product_pages":True},
    }


def add_human_feedback(conn,cid,*,category,signal,source_kind,source_ref=None,note="",review_hash="",policy_hash=""):
    if CRS.active_company()!="LANJING":
        raise ValueError("AQ-04B is restricted to active Lanjing workspace")
    if cid not in PILOT:raise ValueError("not an AQ-04B pilot prospect")
    if not _table_ready(conn):raise ValueError("AQ-04B schema is not installed")
    obj=read_one(conn,cid)
    if review_hash!=obj["aq04_review_hash"] or policy_hash!=obj["policy_hash"] or not review_hash:
        raise ValueError("evidence/policy changed: re-open the review before saving")
    if category!=CATEGORY_NONE and category not in obj["category_options"]:
        raise ValueError("category not supported by the independently audited evidence")
    note=str(note or "").strip()
    if not 12<=len(note)<=800:raise ValueError("review note must be 12-800 characters")
    if source_kind not in ("manual_review","crm_inbound_reply"):
        raise ValueError("unknown feedback source kind")
    customer=None
    if source_kind=="manual_review":
        if signal not in MANUAL_SIGNALS or source_ref is not None:
            raise ValueError("manual preparation notes cannot claim customer response")
    else:
        if signal not in REPLY_SIGNALS or not source_ref:
            raise ValueError("customer feedback must be tied to an existing verified reply")
        customer=obj["metrics"]["customer_id"]
        if not customer:
            raise ValueError("candidate not audited as a promoted CRM customer")
        if str(source_ref) not in {x["id"] for x in _replies(conn,customer)}:
            raise ValueError("reply does not belong to this audited customer")
    # Append-only audit. Caller commits/rolls back in a separate transaction.
    id="A4B-"+uuid.uuid4().hex[:20]
    timestamp=now_str()
    conn.execute(
        """INSERT INTO aq04b_feedback_reviews
           (id,candidate_id,customer_id,review_hash,policy_hash,category,
            signal,source_kind,source_ref,note,actor,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (id,cid,customer,review_hash,policy_hash,category,
         signal,source_kind,source_ref,note,"human_review",timestamp),
    )
    return {"id":id,"candidate_id":cid,"source_kind":source_kind,
            "signal":signal,"saved":True,"outbound_created":False,
            "calibration_weights_changed":False,"created_at":timestamp}
