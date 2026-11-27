#!/usr/bin/env python3
"""M723 signed 4193 outbound-readiness GET: read-only zero mail operations.

Only existing formal owner accounts, fixed loopback URL, no SMTP/IMAP calls,
no queue repair, no profile updates, no credential reads besides the
pre-existing short-lived HMAC transport signing key.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_outbound_m723 as OUTBOUND


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    names=(
        ("mail_alex_lanjing","alex@lanjingchemical.com",4192),
        ("mail_a6e786a997ce430bb9f5","iris@lanjingchemical.com",4193),
    )
    identities=[]
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        for account,address,port in names:
            owner=c.execute(
                """SELECT u.id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
                   WHERE a.id=? AND a.address_normalized=?
                     AND a.company_id='LANJING' AND a.channel='email'
                     AND u.status='active' AND b.permission='owner'
                     AND b.active=1 AND p.transport_key=?""",
                (account,address,f"http://127.0.0.1:{port}")).fetchall()
            if len(owner)!=1:
                raise RuntimeError("Mailbox attribution not unique")
            identities.append((account,owner[0]["id"],port))
    results={}
    with httpx.Client(timeout=12,trust_env=False) as client:
        for account,actor,port in identities:
            path=OUTBOUND.target(account)
            auth=OUTBOUND.signed_headers(account,actor)
            response=client.get("http://127.0.0.1:4193"+path,headers=auth)
            if response.status_code!=200:
                raise RuntimeError("Signed outbound readiness was not accepted")
            report=response.json()
            if (report.get("ok") is not True or
                report.get("account_id")!=account or
                report.get("owner_user_id")!=actor or
                report.get("existing_physical_port")!=port or
                report.get("outbound_authorized") is not False or
                report.get("ready_to_stop_legacy_4192") is not False or
                report.get("smtp_attempts")!=0 or
                report.get("imap_requests")!=0 or
                report.get("formal_crm_writes")!=0 or
                report.get("production_queue_writes")!=0 or
                not isinstance(report.get("migration_blockers"),list) or
                not report["migration_blockers"]):
                raise RuntimeError("Migration safety constraints not proven")
            q=report["physical_queue"]
            history=report.get("historical_exact_reconciliation") or {}
            if (history.get("ok") is not True
                    or history.get("physical_history_count")!=q["record_count"]
                    or history.get("physical_sent_count")!=q[
                        "terminal_status_counts"]["sent"]
                    or history.get("exact_sent_evidence_count",0)>
                        history.get("physical_sent_count",0)
                    or history.get("approved_for_migration") is not False
                    or history.get("sent_or_retried")!=0):
                raise RuntimeError("M724 immutable queue history proof unavailable")
            results[account]={
                "current_port":port,
                "physical_queue_records":q["record_count"],
                "physical_failed":q["terminal_status_counts"]["failed"],
                "in_flight":q["in_flight_count"],
                "duplicate_ids":q["duplicate_external_id_count"],
                "legacy_unbound_formal":
                    report["crm_outbox"]["legacy_unbound_record_count"],
                "delivery_unconfirmed":
                    report["crm_outbox"][
                        "legacy_unbound_delivery_unconfirmed_count"],
                "future_queue":report["future_account_queue_state"],
                "historical_exact_physical_matches":
                    history["exact_sent_evidence_count"],
                "historical_unproven_sent":
                    history["physical_sent_count"]-
                    history["exact_sent_evidence_count"],
                "history_classifications":history["classifications"],
                "migration_blockers":report["migration_blockers"],
                "send_enabled_by_m723":False,
            }
    return {"ok":True,"signed_gateway_port":4193,
            "physical_services_consolidated":False,
            "mail_or_imap_operations":0,"accounts":results}


if __name__=="__main__":
    try:
        print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__},
                         sort_keys=True))
        sys.exit(2)
