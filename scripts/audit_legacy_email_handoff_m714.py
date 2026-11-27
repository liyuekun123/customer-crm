#!/usr/bin/env python3
"""Read-only Alex 4192 physical queue / signed IMAP cutover audit.

Provides aggregate counters and prerequisites. Does not fetch email bodies,
run IMAP scans, send, advance cursors, change customer ownership, or seed
any account. Run from the CRM checkout as a local diagnostic only.
"""
from __future__ import annotations

import collections
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_imap_attestation_m710 as SIGN

CRM=ROOT/"server/data/lanjing_crm.db"
ACCOUNT="mail_alex_lanjing"
MAIL="alex@lanjingchemical.com"
ENDPOINT="http://127.0.0.1:4192"
QUEUE=ROOT.parent/"luoke-email-mcp"/"lanjing_outbox.db"
TRUST=ROOT/"runtime/imap_attestation_public_keys.json"


def _readonly(path:Path):
    conn=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=5)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory=sqlite3.Row
    return conn


def _mid(x):
    return str(x or "").strip().strip("<>").lower()


def audit(*, crm=CRM, queue=QUEUE, trust=TRUST, probe=None):
    counts=collections.Counter()
    problems=[]
    with closing(_readonly(crm)) as c, closing(_readonly(queue)) as q:
        owners=c.execute(
            """SELECT a.address_normalized,a.enabled,a.verification_status,
                 p.transport_key,p.status,b.user_id,u.role
               FROM channel_accounts a
               JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
               JOIN user_channel_bindings b ON b.account_id=a.id AND b.active=1
               JOIN crm_users u ON u.id=b.user_id AND u.status='active'
               WHERE a.id=? AND b.permission='owner'""",(ACCOUNT,)).fetchall()
        binding=(len(owners)==1 and owners[0]["address_normalized"]==MAIL
                 and owners[0]["verification_status"]=="verified"
                 and owners[0]["status"]=="ready"
                 and owners[0]["transport_key"]==ENDPOINT
                 and owners[0]["role"] in ("admin","sales"))
        if not binding:
            problems.append("formal_physical_account_binding_not_verified")
        validated_owner=owners[0]["user_id"] if binding else None
        physical=[dict(row) for row in q.execute(
            """SELECT external_id,msgid,smtp_message_id,request_hash,
                      to_addr,cc,status FROM outbox""")]
        by_id=collections.defaultdict(list)
        by_mid=collections.Counter()
        for job in physical:
            by_id[job["external_id"]].append(job)
            if _mid(job["smtp_message_id"]):
                by_mid[_mid(job["smtp_message_id"])]+=1
        all_mids=collections.Counter(
            _mid(row[0]) for row in c.execute(
              "SELECT smtp_message_id FROM email_outbox WHERE smtp_message_id IS NOT NULL")
            if _mid(row[0]))
        crms=c.execute(
          """SELECT e.id,e.status,e.sales_owner_user_id,e.mailbox_account_id,
                   e.smtp_message_id,e.email_mcp_msgid,e.content_hash,
                   e.to_addr,e.cc,c.owner_user_id AS customer_owner,
                   c.excluded AS customer_excluded,c.merged_into
             FROM email_outbox e LEFT JOIN customers c ON c.id=e.customer_id
             WHERE e.status IN ('sent','sent_archive_failed')
               AND e.mailbox_account_id IS NULL""").fetchall()
        for row in crms:
            counts["unattributed_sent_total"]+=1
            original=dict(row)
            jobs=by_id.get(original["id"],[])
            if len(jobs)!=1:
                counts["missing_or_ambiguous_physical_job"]+=1
                continue
            j=jobs[0]
            if (
                original["status"]=="sent" and j["status"]=="sent"
                and _mid(j["smtp_message_id"]) and
                _mid(j["smtp_message_id"])==_mid(original["smtp_message_id"])
                and all_mids[_mid(j["smtp_message_id"])]==1
                and by_mid[_mid(j["smtp_message_id"])]==1
                and j["msgid"]==original["email_mcp_msgid"]
                and j["request_hash"]==original["content_hash"]
                and j["to_addr"]==original["to_addr"]
                and (j["cc"] or "")==(original["cc"] or "")
            ):
                counts["exact_physical_smtp_proven"]+=1
                if (validated_owner is not None
                    and original["sales_owner_user_id"]==validated_owner
                    and original["customer_owner"]==validated_owner
                    and not original["customer_excluded"]
                    and original["merged_into"] is None):
                    counts["owner_and_customer_proven_candidates"]+=1
                else:
                    counts["owner_or_customer_insufficient"]+=1
            else:
                counts["physical_queue_evidence_mismatch"]+=1
        cursor={}
        for stream in ("replies","bounces"):
            row=c.execute(
                """SELECT uidvalidity,last_uid,last_sync_at,last_error
                   FROM email_sync_state WHERE scope=? AND folder='INBOX'""",
                (f"{stream}:INBOX:{MAIL}",)).fetchone()
            personal=c.execute(
                """SELECT uidvalidity,last_uid FROM email_account_sync_cursors
                   WHERE account_id=? AND stream=? AND folder='INBOX'""",
                (ACCOUNT,stream)).fetchone()
            cursor[stream]={
                "legacy_generation":str(row["uidvalidity"] or "") if row else "",
                "legacy_last_uid":int(row["last_uid"]) if row else None,
                "legacy_last_sync_at":row["last_sync_at"] if row else None,
                "legacy_error_present":bool(row and row["last_error"]),
                "personal_cursor_present":personal is not None,
                "personal_cursor_matches_old_generation_and_position":(
                    personal is not None and row is not None
                    and str(personal["uidvalidity"])==str(row["uidvalidity"])
                    and int(personal["last_uid"])>=int(row["last_uid"])),
            }
            if not cursor[stream]["personal_cursor_matches_old_generation_and_position"]:
                problems.append(f"{stream}_cursor_handoff_missing")
        active_leases=c.execute(
            """SELECT count(*) FROM email_account_sync_leases
               WHERE account_id=? AND lease_token IS NOT NULL
                 AND lease_expires_at>strftime('%s','now')""",
            (ACCOUNT,)).fetchone()[0]
        if active_leases:
            problems.append("active_personal_inbound_lease")
        pinned=bool(SIGN.load_pin(str(trust),ACCOUNT))
        required=SIGN.signing_required(str(trust),ACCOUNT)
        if not pinned:problems.append("alex_public_pin_missing")
        if not required:problems.append("alex_signed_scan_not_enforced")
        if cursor["replies"]["legacy_generation"]!=cursor["bounces"]["legacy_generation"]:
            problems.append("legacy_reply_bounce_generation_mismatch")
        if any(x["legacy_error_present"] for x in cursor.values()):
            problems.append("legacy_sync_errors_present")
    status={}
    if probe is None:
        try:
            with httpx.Client(timeout=4,trust_env=False) as client:
                resp=client.get(ENDPOINT+"/health")
                resp.raise_for_status()
                status=resp.json()
        except (httpx.HTTPError,ValueError):
            status={}
    else:
        status=probe
    signature_ready=(
        status.get("ok") is True and status.get("mailbox_id")==MAIL
        and status.get("company_id")=="LANJING"
        and (status.get("imap_attestation") or {}).get("signing_ready") is True)
    if not signature_ready:problems.append("physical_signer_not_ready")
    # A good audit report is not a permission to hot-cutover: the legacy
    # worker must be quiesced and the full dual-cursor snapshot planted
    # atomically by a separately approved, stopped-service procedure.
    problems.append("offline_quiescence_and_atomic_handoff_not_completed")
    return {
        "ok":True,"read_only":True,"physical_signer_ready":signature_ready,
        "public_pin_installed":pinned,"signed_receipt_required":required,
        "formal_mailbox_verified":binding,
        "counts":dict(sorted(counts.items())),
        "cursor":cursor,"active_personal_leases":active_leases,
        "production_cutover_completed":False,
        "remaining_requirements":sorted(set(problems)),
    }


if __name__=="__main__":
    print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
