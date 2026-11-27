"""AQ-04E: prepare exactly three Lanjing pilot emails into awaiting_approval.

The user requested to continue after manually adding three prospects to CRM.
This is an *agent-prepared* review draft, not a human confirmation or send
authorization. Dry-run by default; production requires explicit --apply.
"""
from __future__ import annotations
import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import aq04d_outbox_handoff as HANDOFF
import company_runtime_scope as CRS

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
FROZEN=(ROOT/"server/data/luoke_crm.db").resolve()
QA=(ROOT/"backups/aq04e_before_review_queue_20261023_095134/lanjing_qa.db").resolve()
PILOTS=("PRO-0008","PRO-0020","PRO-0026")
ACK="user_requested_prepare_approval_drafts"


def _safe_db(path):
    resolved=Path(path).resolve()
    if resolved==FROZEN or resolved not in {LIVE,QA}:
        raise ValueError("AQ-04E permits only live Lanjing or its fixed isolated QA copy")
    if CRS.active_company()!="LANJING" or HANDOFF.LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("active company must be Lanjing, never Luoke")
    return resolved


def prepare(path,apply=False):
    db=_safe_db(path)
    conn=sqlite3.connect(str(db),timeout=25)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        # CLI runners do not execute FastAPI startup. Load exact deployed
        # signature bytes from the same active DB, matching app._startup().
        settings=conn.execute(
            "SELECT signature_text,signature_html FROM email_signature_settings "
            "WHERE company_id='LANJING'"
        ).fetchone()
        if not settings or "Qingdao Lanjing Chemical" not in str(settings["signature_text"]):
            raise ValueError("configured Lanjing signature missing")
        HANDOFF.LBC.EMAIL_SIGNATURE_TEXT=settings["signature_text"]
        HANDOFF.LBC.EMAIL_SIGNATURE_HTML=settings["signature_html"]
        before={name:conn.execute("SELECT COUNT(*) FROM "+name).fetchone()[0] for name in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_product_matches","aq04c_review_proposals")}
        existing={}
        fresh={}
        for cid in PILOTS:
            person=conn.execute("SELECT id,crm_customer_id,discovery_status FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
            if not person or person["discovery_status"]!="promoted_to_crm" or not person["crm_customer_id"]:
                raise ValueError("candidate not formally promoted "+cid)
            customer=person["crm_customer_id"]
            prior=conn.execute("SELECT * FROM email_outbox WHERE customer_id=?",(customer,)).fetchall()
            if prior:
                if len(prior)!=1:
                    raise ValueError("multiple outbox entries; manual review "+cid)
                record=dict(prior[0])
                try:meta=json.loads(record.get("ai_metadata_json") or "{}")
                except (ValueError,TypeError):meta={}
                if meta.get("aq04d_candidate_id")!=cid or meta.get("preparation_origin")!="assistant_on_user_request":
                    raise ValueError("unrelated outbox requires manual review "+cid)
                existing[cid]={"id":record["id"],"status":record["status"]}
                continue
            ready=HANDOFF.preflight(conn,cid)
            if not ready["eligible"]:
                raise ValueError(cid+" blocked: "+";".join(ready["reasons"]))
            if apply:
                result=HANDOFF.handoff(conn,cid,revision=ready["revision"],
                                      review_hash=ready["review_hash"],
                                      policy_hash=ready["policy_hash"],
                                      confirmation=ACK,
                                      preparation_origin="assistant_on_user_request")
                fresh[cid]=result
            else:
                fresh[cid]={"customer_id":customer,"to":ready["recipient_email"],
                            "status_if_applied":"awaiting_approval"}
        after={name:conn.execute("SELECT COUNT(*) FROM "+name).fetchone()[0] for name in before}
        for name in before:
            expected=before[name]+(len(fresh) if apply and name=="email_outbox" else 0)
            if after[name]!=expected:
                raise ValueError("unexpected commercial count drift in "+name)
        if apply and conn.execute("SELECT COUNT(*) FROM email_outbox WHERE ai_metadata_json LIKE '%aq04d_candidate_id%' AND status='awaiting_approval'").fetchone()[0]<len(fresh):
            raise ValueError("expected newly-created pending drafts missing")
        if apply:
            # Do not commit if any draft can be scheduled or has a spoofed
            # operator confirmation. Only human review should follow.
            for cid,item in fresh.items():
                record=conn.execute("SELECT * FROM email_outbox WHERE id=?",(item["outbox_id"],)).fetchone()
                if not record:
                    raise ValueError("new review draft missing "+cid)
                row=dict(record)
                meta=json.loads(row.get("ai_metadata_json") or "{}")
                if (row["status"]!="awaiting_approval" or
                    row["approval_status"]!="awaiting_approval" or
                    any(row.get(field) is not None for field in
                        ("sent_at","send_at_utc","approved_at","scheduled_at")) or
                    not row.get("send_at_beijing") or
                    row.get("cc") is not None or row.get("task_id") is not None or
                    meta.get("preparation_origin")!="assistant_on_user_request" or
                    meta.get("operator_confirmation") is not False or
                    meta.get("dispatch_authorized") is not False or
                    row["customer_id"]!=item["customer_id"]):
                    raise ValueError("outbound authorization drift "+cid)
                if not HANDOFF.EOS.signature_payload_consistent(row):
                    raise ValueError("Lanjing signature mismatch "+cid)
        result={"mode":"applied" if apply else "dry_run","created":fresh,
                "already_prepared":existing,"before_counts":before,"after_counts":after,
                "sent":False,"scheduled":False,"approved":False,"company":"LANJING"}
        if apply:conn.commit()
        else:conn.rollback()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:conn.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--database",default=str(LIVE))
    parser.add_argument("--apply",action="store_true")
    opt=parser.parse_args()
    print(json.dumps(prepare(opt.database,opt.apply),ensure_ascii=False,indent=2))
