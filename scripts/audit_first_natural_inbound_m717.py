#!/usr/bin/env python3
"""Read-only first real signed inbox-arrival audit; no IMAP or SMTP I/O."""
import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_first_arrival_audit_m717 as AUDIT

ACCOUNTS={"Alex":"mail_alex_lanjing","Iris":"mail_a6e786a997ce430bb9f5"}
# Preserved M715 / prior Iris cutover checkpoints; never derive from the
# rolling live cursor (that would erase the first new arrival evidence).
BASELINES={
 "mail_alex_lanjing":{
  "replies":{"uidvalidity":"1792367158","last_uid":43},
  "bounces":{"uidvalidity":"1792367158","last_uid":43}},
 "mail_a6e786a997ce430bb9f5":{
  "replies":{"uidvalidity":"1792367097","last_uid":13},
  "bounces":{"uidvalidity":"1792367097","last_uid":13}},
}

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--strict",action="store_true",
                        help="exit 2 on integrity findings (safe for monitoring)")
    args=parser.parse_args()
    file=ROOT/"server/data/lanjing_crm.db"
    with closing(sqlite3.connect(file.resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=10)) as conn:
        conn.execute("PRAGMA query_only=ON")
        report=AUDIT.audit(
            conn,accounts=ACCOUNTS,baselines=BASELINES,
            key_file=ROOT/"runtime/imap_attestation_public_keys.json")
    print(json.dumps(report,ensure_ascii=False,indent=2,sort_keys=True))
    if args.strict and not report["healthy"]:
        sys.exit(2)
