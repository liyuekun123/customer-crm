"""Explicit operator recovery of an allowlisted set of signed pre-SMTP failures.
Default is read-only. --apply creates unapproved copies, never sends.
"""
import argparse,json,os,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
os.environ["CRM_DB"]=str(ROOT/"server/data/lanjing_crm.db")
sys.path.insert(0,str(ROOT/"server"))
import db
import sqlite3
import email_4193_presend_review_recovery as R
import multi_sales_step4_transport as T

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--ids",nargs="+",required=True)
    p.add_argument("--apply",action="store_true")
    a=p.parse_args()
    if len(a.ids)>50 or len(set(a.ids))!=len(a.ids):p.error("unique explicit IDs, max 50")
    for eid in a.ids:
        try:
            ro=sqlite3.connect("file:"+os.environ["CRM_DB"]+"?mode=ro",uri=True,timeout=5)
            ro.row_factory=sqlite3.Row
            ro.execute("PRAGMA query_only=ON")
            try:
                row=ro.execute("SELECT * FROM email_outbox WHERE id=?",(eid,)).fetchone()
                if not row:raise R.RecoveryRefused("missing_original")
                old=dict(row)
                existing=R._existing(ro,old)
                if existing:print(json.dumps(existing,ensure_ascii=False));continue
                receipt=T.receipt(ro,old["sales_owner_user_id"],eid)
                R.validate(ro,old,receipt)
            finally:ro.close()
            if not a.apply:print(json.dumps({"old_id":eid,"eligible":True,"read_only":True}));continue
            con=db.get_conn(os.environ["CRM_DB"])
            try:
                result=R.restore(con,eid,receipt)
                con.commit()
                print(json.dumps(result,ensure_ascii=False))
            except BaseException:con.rollback();raise
            finally:con.close()
        except Exception as e:
            print(json.dumps({"old_id":eid,"eligible":False,"error":type(e).__name__,
                              "reason":str(e)[:160]},ensure_ascii=False))
if __name__=="__main__":main()
