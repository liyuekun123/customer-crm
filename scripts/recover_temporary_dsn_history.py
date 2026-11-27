"""Read signed historical DSNs without cursor rewind. Apply only verified
temporary evidence to pre-existing quarantined receipts; no sends."""
import argparse,json,sqlite3,sys,os
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_step3_http as HTTP
import multi_sales_imap_attestation_m710 as A
import multi_sales_mailbox as M
import multi_sales_inbound_pipeline as P
import email_bounce_service as B
from db import now_str

def candidates(db):
    c=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True);c.row_factory=sqlite3.Row
    try:return [dict(r) for r in c.execute("""SELECT q.*,b.user_id owner_user_id
       FROM email_account_inbound_review q JOIN user_channel_bindings b ON b.account_id=q.account_id
       WHERE q.stream='bounces' AND q.folder='INBOX' AND q.status='needs_review'
       AND q.reason='unsupported_or_unparsed_bounce' AND b.active=1 AND b.permission='owner'
       AND (q.assigned_user_id IS NULL OR q.assigned_user_id=b.user_id)
       ORDER BY q.account_id,q.uid""")]
    finally:c.close()

def read_one(c,transport,row):
    account=row["account_id"];owner=row["owner_user_id"];uid=int(row["uid"]);after=uid-1
    m=M.bound_mailbox(c,owner,account)
    nonce=A.nonce()
    data=transport.request(c,owner,account,"POST","/imap/bounces",{"folder":"INBOX","after_uid":after,"limit":1,"receipt_nonce":nonce})
    pin=A.load_pin(os.environ.get("LANJING_IMAP_TRUSTED_KEYS_FILE") or str(ROOT/"runtime/step5_imap_attestation_public_keys.json"),account)
    proof=A.verify_scan(data,public_b64=pin,expected_account_id=account,expected_mailbox_id=m["address_normalized"],endpoint="/imap/bounces",request_nonce=nonce,folder="INBOX",after_uid=after)
    if str(data.get("uidvalidity"))!=str(row["uidvalidity"]):return "uidvalidity_changed",[],proof
    rec=next((x for x in data.get("records",[]) if int(x["uid"])==uid),None)
    if not rec:return "uid_unavailable",[],proof
    if rec.get("kind")!="bounce":return "still_unparsed_or_non_dsn",[],proof
    valid=[]
    for e in rec.get("bounces",[]):
        if B.classify_permanent_bounce(e)["classification"]!="temporary":return "not_pure_temporary",[],proof
        ev={**e,"folder":f"acct:{account}:INBOX","imap_uidvalidity":str(row["uidvalidity"]),"uid":str(uid)}
        original,reason=P._bounce_match(c,account,owner,ev)
        if reason!="verified_bounce":return reason,[],proof
        valid.append((ev,original["id"]))
    proof["scan_sha256"]=data["attestation"]["scan_sha256"]
    return ("verified_temporary" if valid else "empty"),valid,proof

def apply(c,row,valid,proof):
    key=(row["account_id"],"bounces","INBOX",str(row["uidvalidity"]),row["uid"])
    old=c.execute("SELECT status FROM email_account_inbound_review WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?",key).fetchone()
    if not old or old[0]!="needs_review":return "already_resolved"
    receipt=c.execute("SELECT event_id FROM email_account_message_receipts WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=?",key).fetchone()
    if not receipt or receipt[0]:return "receipt_missing_or_already_linked"
    event_id=None;customer=None
    for ev,expected in valid:
        original,reason=P._bounce_match(c,row["account_id"],row["owner_user_id"],ev)
        if reason!="verified_bounce" or original["id"]!=expected:raise RuntimeError("original_changed")
        result=B.ingest_bounce(c,ev)
        if result.get("match_status")!="temporary_applied":raise RuntimeError("temporary_not_applied")
        event_id=result.get("event_id") or event_id;customer=original["customer_id"]
    if event_id:
        c.execute("UPDATE email_account_message_receipts SET event_id=? WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=? AND event_id IS NULL",(event_id,*key))
    c.execute("""UPDATE email_account_inbound_review SET status='recovered',linked_customer_id=?,resolved_at=?,resolution_reason=?
      WHERE account_id=? AND stream=? AND folder=? AND uidvalidity=? AND uid=? AND status='needs_review'""",
      (customer,now_str(),"verified_temporary_dsn:"+proof["scan_sha256"],*key))
    return "recovered"

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--apply",action="store_true");ap.add_argument("--only-uid",type=int);ap.add_argument("--only-account");args=ap.parse_args()
    db=(ROOT/"server/data/lanjing_crm.db").resolve();t=HTTP.Step3InboundTransport(database=db)
    report=[]
    for row in candidates(db):
        if args.only_uid and int(row["uid"])!=args.only_uid:continue
        if args.only_account and row["account_id"]!=args.only_account:continue
        out={"account":row["account_id"],"uid":row["uid"]}
        try:
            with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as c:
                c.row_factory=sqlite3.Row;status,valid,proof=read_one(c,t,row)
            out.update(status=status,outbox=[i for _,i in valid])
            if args.apply and status=="verified_temporary":
                import multi_sales_formal_business as F
                out["status"]=F._tx(db,lambda c:apply(c,row,valid,proof))
        except Exception as exc:out["status"]="error:"+type(exc).__name__;out["error"]=str(exc)[:240]
        report.append(out);print(json.dumps(out,ensure_ascii=False),flush=True)
    return report
if __name__=="__main__":main()
