#!/usr/bin/env python3
"""Audited local data correction; default read-only. Never sends or calls AI/QEV."""
import argparse,json,os,sqlite3,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
path=root/'server/data/lanjing_crm.db'
os.environ['CRM_ACTIVE_COMPANY']='LANJING'
os.environ['CRM_OUTBOUND_BRAND']='lanjing'
os.environ['CRM_DB']=str(path)
sys.path.insert(0,str(root/'server'))
import lanjing_intake_trial_service as T

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--execute',action='store_true')
    args=p.parse_args()
    c=sqlite3.connect(str(path) if args.execute else 'file:'+str(path)+'?mode=ro',uri=not args.execute,timeout=15)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    try:
        if args.execute:c.execute('BEGIN IMMEDIATE')
        else:c.execute('PRAGMA query_only=ON')
        report=T.repair_card_import_holds(c,apply=args.execute)
        if args.execute:
            # Normal replacement scanner only; no MX/QEV/provider or send.
            report['replacement_claims']=T.reconcile_named_priority_existing_reviews(c,limit=10)
            c.commit()
        print(json.dumps(report,ensure_ascii=False))
    except BaseException:
        c.rollback();raise
    finally:c.close()

if __name__=='__main__':main()
