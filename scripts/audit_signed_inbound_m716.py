#!/usr/bin/env python3
"""Read-only post-cutover inbox health, no remote IMAP or customer changes."""
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_signed_inbound_health_m716 as AUDIT

DB=ROOT/"server/data/lanjing_crm.db"
ACCOUNTS={"Alex":"mail_alex_lanjing","Iris":"mail_a6e786a997ce430bb9f5"}

if __name__=="__main__":
    with closing(sqlite3.connect(
        DB.resolve().as_uri()+"?mode=ro",uri=True,timeout=8)) as conn:
        conn.execute("PRAGMA query_only=ON")
        report=AUDIT.audit(
            conn,accounts=ACCOUNTS,alex_account_id=ACCOUNTS["Alex"],
            key_file=ROOT/"runtime/imap_attestation_public_keys.json",
            activation_marker=ROOT/"runtime/alex_inbound_cutover_m715.active")
    print(json.dumps(report,ensure_ascii=False,sort_keys=True,indent=2))
